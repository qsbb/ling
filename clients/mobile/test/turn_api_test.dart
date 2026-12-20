import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:ling_mobile/api/ling_api.dart';
import 'package:ling_mobile/models/contracts.dart';

http.Response jsonResponse(Object value, [int status = 200]) =>
    http.Response.bytes(utf8.encode(jsonEncode(value)), status);

LingApi client(http.Response Function(http.Request request) send) => LingApi(
      baseUrl: 'http://localhost',
      client: MockClient((request) async => send(request)),
    );

void main() {
  test('拒绝停止时保留服务端错误', () async {
    final api = client((request) => jsonResponse({
          'error': {
            'code': 'conflict',
            'message': '尝试已被替换',
            'retriable': false
          },
        }, 409));
    addTearDown(api.dispose);
    await expectLater(
        api.stop('t'),
        throwsA(isA<LingApiException>()
            .having((e) => e.code, 'code', 'conflict')
            .having((e) => e.message, 'message', '尝试已被替换')));
  });

  test('未知尝试不能猜成 1，非终态不能按旧重放的事件名判失败', () {
    final turn = TurnView.fromJson({'turn_id': 't', 'state': 'streaming'});
    expect(turn.attempt, isNull);
    expect(
        const ChatEvent(name: 'turn.failed', data: {'state': 'streaming'})
            .isFailure,
        isFalse);
    expect(
        const ChatEvent(name: 'turn.finished', data: {'state': 'completed'})
            .isTerminal,
        isTrue);
    expect(
        const ChatEvent(name: 'turn.finished', data: {'state': 'unknown'})
            .isTerminal,
        isFalse);
    expect(
        const ChatEvent(name: 'turn.checking', data: {}).isTerminal, isFalse);
  });
  test('原尝试沿用到停止、重试和续传，旧版省略参数', () async {
    final requests = <String>[];
    final api = client((request) {
      requests.add(
          '${request.method} ${request.url.path}${request.url.hasQuery ? "?${request.url.query}" : ""}');
      if (request.url.path.endsWith('/stop')) {
        return jsonResponse({
          'turn_id': 't',
          'attempt': 7,
          'state': 'stopping',
          'was_running': false
        });
      }
      expect(request.headers['Accept'], 'text/event-stream');
      return http.Response.bytes(
          utf8.encode(
              ': ping\r\n\r\nevent:turn.snapshot\r\ndata:{"attempt":7,\r\ndata: "text":"半句"}\r\n\r\n'),
          200);
    });
    addTearDown(api.dispose);
    final receipt = await api.stop('t', attempt: 7);
    expect(receipt.attempt, 7);
    expect(receipt.wasRunning, isFalse);
    expect(receipt.state, 'stopping');
    final event = await api.resume('t', attempt: 7, since: 2).single;
    expect(event.delta, '半句');
    expect(event.attempt, 7);
    await api.retry('t', attempt: 7).drain<void>();
    await api.stop('t');
    await api.resume('t').drain<void>();
    await api.retry('t').drain<void>();
    expect(requests, [
      'POST /v1/turns/t/stop?attempt=7',
      'GET /v1/turns/t/resume?attempt=7&since=2',
      'POST /v1/turns/t/retry?attempt=7',
      'POST /v1/turns/t/stop',
      'GET /v1/turns/t/resume?since=0',
      'POST /v1/turns/t/retry',
    ]);
  });

  test('续传、重试和发送均保留拒绝状态，无法解析的正文也不视为成功', () async {
    final api = client((_) => http.Response('unknown', 409));
    addTearDown(api.dispose);
    for (final stream in [
      api.send('s', '原文', clientTurnId: 'c'),
      api.retry('t'),
      api.resume('t')
    ]) {
      await expectLater(
          stream.single,
          throwsA(isA<LingApiException>()
              .having((e) => e.statusCode, 'status', 409)
              .having((e) => e.rejected, 'rejected', true)));
    }
  });
}
