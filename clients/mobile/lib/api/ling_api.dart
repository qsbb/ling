import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:http/http.dart' as http;

import '../models/contracts.dart';

/// ling HTTP/SSE 客户端。
///
/// 与 Web 端使用**同一套**契约（docs/API-WEB-V1.md）：
/// 认证走 cookie，聊天走 `POST /v1/sessions/{id}/turns` 的 SSE。
/// 本类不缓存权威历史；刷新即重取。
class LingApi {
  LingApi({required this.baseUrl, http.Client? client})
      : _client = client ?? http.Client();

  final String baseUrl;
  final http.Client _client;
  String? _sessionCookie;

  bool get isAuthenticated => _sessionCookie != null;

  Map<String, String> get _headers => {
        'Content-Type': 'application/json',
        if (_sessionCookie != null) 'Cookie': _sessionCookie!,
      };

  void _absorbCookies(http.BaseResponse response) {
    final raw = response.headers['set-cookie'];
    if (raw == null) return;
    // 只取 ling_sid，忽略其它 cookie 属性
    for (final part in raw.split(';')) {
      final trimmed = part.trim();
      if (trimmed.startsWith('ling_sid=')) {
        _sessionCookie = trimmed.split(';').first;
        return;
      }
    }
  }

  Future<AuthState> login(String username, String password) async {
    final response = await _client.post(
      Uri.parse('$baseUrl/v1/auth/login'),
      headers: {'Content-Type': 'application/json'},
      body: jsonEncode({'username': username, 'password': password}),
    );
    if (response.statusCode != 200) {
      throw LingApiException.fromResponse(response);
    }
    _absorbCookies(response);
    return AuthState.fromJson(
      jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>,
    );
  }

  Future<AuthState?> me() async {
    if (_sessionCookie == null) return null;
    final response = await _client.get(
      Uri.parse('$baseUrl/v1/auth/me'),
      headers: _headers,
    );
    if (response.statusCode == 401) {
      _sessionCookie = null;
      return null;
    }
    if (response.statusCode != 200) {
      throw LingApiException.fromResponse(response);
    }
    return AuthState.fromJson(
      jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>,
    );
  }

  Future<void> changePassword(String current, String next) async {
    final response = await _client.post(Uri.parse('$baseUrl/v1/auth/password'),
        headers: _headers, body: jsonEncode({'current': current, 'new': next}));
    if (response.statusCode != 204) {
      throw LingApiException.fromResponse(response);
    }
    _absorbCookies(response);
  }

  Future<void> logout() async {
    final headers = _headers;
    _sessionCookie = null;
    await _client.post(Uri.parse('$baseUrl/v1/auth/logout'), headers: headers);
  }

  Future<List<ChatSession>> sessions() async {
    final response = await _client.get(
      Uri.parse('$baseUrl/v1/sessions'),
      headers: _headers,
    );
    if (response.statusCode != 200) {
      throw LingApiException.fromResponse(response);
    }
    final data =
        jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
    return (data['sessions'] as List<dynamic>)
        .map((e) => ChatSession.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<ChatSession> createSession({String? title}) async {
    final response = await _client.post(
      Uri.parse('$baseUrl/v1/sessions'),
      headers: _headers,
      body: jsonEncode({'title': title}),
    );
    if (response.statusCode != 201) {
      throw LingApiException.fromResponse(response);
    }
    return ChatSession.fromJson(
      jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>,
    );
  }

  Future<MessagePage> messages(String sessionId, {int limit = 100}) =>
      _messages(
          Uri.parse('$baseUrl/v1/sessions/$sessionId/messages?limit=$limit'));

  Future<MessagePage> groupMessages(String groupId,
          {String? before, int limit = 100}) =>
      _messages(Uri.parse(
              '$baseUrl/v1/groups/${Uri.encodeComponent(groupId)}/messages')
          .replace(queryParameters: {
        'limit': '$limit',
        if (before != null) 'before': before
      }));

  Future<MessagePage> _messages(Uri uri) async {
    final response = await _client.get(
      uri,
      headers: _headers,
    );
    if (response.statusCode != 200) {
      throw LingApiException.fromResponse(response);
    }
    return MessagePage.fromJson(
      jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>,
    );
  }

  Stream<ChatEvent> send(String sessionId, String text,
      {required String clientTurnId}) {
    final request = http.Request(
        'POST', Uri.parse('$baseUrl/v1/sessions/$sessionId/turns'));
    request.headers.addAll(_headers);
    request.body = jsonEncode({'client_turn_id': clientTurnId, 'text': text});
    return _events(request);
  }

  Uri _turnUri(String turnId, String action, int? attempt, {int? since}) {
    final query = {
      if (attempt != null) 'attempt': '$attempt',
      if (since != null) 'since': '$since',
    };
    final uri =
        Uri.parse('$baseUrl/v1/turns/${Uri.encodeComponent(turnId)}/$action');
    return query.isEmpty ? uri : uri.replace(queryParameters: query);
  }

  Stream<ChatEvent> retry(String turnId, {int? attempt}) =>
      _events(http.Request('POST', _turnUri(turnId, 'retry', attempt)));

  Stream<ChatEvent> resume(String turnId, {int? attempt, int since = 0}) =>
      _events(http.Request(
          'GET', _turnUri(turnId, 'resume', attempt, since: since)));

  Future<StopReceipt> stop(String turnId, {int? attempt}) async {
    final response = await _client
        .post(_turnUri(turnId, 'stop', attempt), headers: _headers)
        .timeout(const Duration(seconds: 30));
    if (response.statusCode != 200) {
      throw LingApiException.fromResponse(response);
    }
    final body = jsonDecode(utf8.decode(response.bodyBytes));
    if (body is! Map<String, dynamic>) {
      throw const FormatException('无法读取停止回执');
    }
    return StopReceipt.fromJson(body);
  }

  Stream<ChatEvent> _events(http.Request request) async* {
    request.headers.addAll({..._headers, 'Accept': 'text/event-stream'});
    final response =
        await _client.send(request).timeout(const Duration(seconds: 30));
    if (response.statusCode != 200) {
      throw LingApiException.fromResponse(await _readErrorResponse(response));
    }
    // 按行解析，兼容 UTF-8 跨块、CRLF、心跳和多行 data。
    final lines = response.stream
        .timeout(const Duration(seconds: 45))
        .transform(utf8.decoder)
        .transform(const LineSplitter());
    var name = '';
    final data = <String>[];
    await for (final line in lines) {
      if (line.isEmpty) {
        if (name.isNotEmpty && data.isNotEmpty) {
          final event = ChatEvent.fromWire(name, jsonDecode(data.join('\n')));
          if (event != null) yield event;
        }
        data.clear();
        name = '';
      } else if (line.startsWith('event:')) {
        name = line.substring(6).trim();
      } else if (line.startsWith('data:')) {
        data.add(line.substring(5).trimLeft());
      }
    }
  }

  void dispose() => _client.close();
}

/// 把**非 200** 的流式响应读成 [http.Response]，交给
/// [LingApiException.fromResponse] 解析。
///
/// 只在错误分支调用：此时服务端返回的是一段契约形状的错误 JSON，不会开始 SSE，
/// 所以把 body 读进内存是安全的。但仍设 [maxBytes] 上限——代理的错误页、被劫持
/// 的流都可能给出没有尽头的 body，移动端不该为此把内存耗光。
Future<http.Response> _readErrorResponse(
  http.StreamedResponse response, {
  int maxBytes = 64 * 1024,
}) async {
  final builder = BytesBuilder(copy: false);
  await for (final chunk in response.stream) {
    if (builder.length + chunk.length > maxBytes) {
      builder.add(chunk.sublist(0, maxBytes - builder.length));
      break;
    }
    builder.add(chunk);
  }
  return http.Response.bytes(
    builder.takeBytes(),
    response.statusCode,
    request: response.request,
    headers: response.headers,
    // 故意不复制 isRedirect / persistentConnection / reasonPhrase：
    // fromResponse 只读 bodyBytes 与 statusCode，多传参数只会让这段代码
    // 绑死在较新的 http 版本上（pubspec 的下限是 ^1.2.2，而 CI 不锁 lockfile）。
  );
}

class LingApiException implements Exception {
  LingApiException(
      {required this.code,
      required this.message,
      required this.retriable,
      this.statusCode});

  final String code;
  final String message;
  final bool retriable;
  final int? statusCode;
  bool get rejected =>
      statusCode != null &&
      statusCode! >= 400 &&
      statusCode! < 500 &&
      statusCode != 408;

  factory LingApiException.fromResponse(http.Response response) {
    try {
      final body =
          jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
      final error = body['error'] as Map<String, dynamic>?;
      if (error != null) {
        return LingApiException(
          statusCode: response.statusCode,
          code: error['code'] as String? ?? 'internal',
          message: error['message'] as String? ?? '请求失败',
          retriable: error['retriable'] as bool? ?? false,
        );
      }
    } catch (_) {
      // 响应不是契约形状，落到下面的兜底
    }
    return LingApiException(
      statusCode: response.statusCode,
      code: 'internal',
      message: '请求失败 HTTP ${response.statusCode}',
      retriable: response.statusCode >= 500,
    );
  }

  @override
  String toString() => '$code: $message';
}
