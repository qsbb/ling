import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:ling_mobile/api/ling_api.dart';
import 'package:ling_mobile/models/contracts.dart';
import 'package:ling_mobile/screens/chat_screen.dart';

const auth = AuthState(
    userId: 'u',
    username: 'u',
    displayName: '用户',
    subjectId: 's',
    role: 'owner',
    configRevision: 1,
    testMode: false);

const user = {
  'message_id': 'user',
  'role': 'user',
  'text': '在吗',
  'turn_id': 't',
  'state': 'completed',
  'sequence': 1,
};

String frame(String name, int? attempt,
    [Map<String, dynamic> fields = const {}]) {
  final body = {
    'turn_id': 't',
    if (attempt != null) 'attempt': attempt,
    ...fields
  };
  return 'event: $name\ndata: ${jsonEncode(body)}\n\n';
}

String started(int? attempt) =>
    frame('turn.started', attempt, {'user_message': user});
String delta(int attempt, String text, [int? sequence]) => frame('delta',
    attempt, {'text': text, if (sequence != null) 'sequence': sequence});

http.StreamedResponse stream(String text) =>
    http.StreamedResponse(Stream.value(utf8.encode(text)), 200);
http.StreamedResponse json(Object value, [int status = 200]) =>
    http.StreamedResponse(Stream.value(utf8.encode(jsonEncode(value))), status);
http.StreamedResponse conflict() => json({
      'error': {'code': 'conflict', 'message': '尝试已过期', 'retriable': false}
    }, 409);

class ChatServer extends http.BaseClient {
  final calls = <String>[];
  List<Map<String, dynamic>> sessions = [
    {'session_id': 's', 'title': '当前会话'},
    {'session_id': 'other', 'title': '另一个会话'},
  ];
  final inputs = <Map<String, dynamic>>[];
  late http.StreamedResponse Function() sendTurn;
  http.StreamedResponse Function() resume = conflict;
  http.StreamedResponse Function() retry = conflict;
  http.StreamedResponse Function() stop = conflict;
  List<Map<String, dynamic>> messages = [];
  Map<String, dynamic>? active;
  http.StreamedResponse Function(Uri)? groupPage;

  @override
  Future<http.StreamedResponse> send(http.BaseRequest request) async {
    final uri = request.url;
    calls.add(
        '${request.method} ${uri.path}${uri.hasQuery ? "?${uri.query}" : ""}');
    final body = await request.finalize().bytesToString();
    switch (uri.path) {
      case '/v1/sessions':
        if (request.method == 'POST') {
          return json(
              {'session_id': 's', 'channel': 'web', 'title': '新的对话'}, 201);
        }
        return json({'sessions': sessions});
      case '/v1/groups/g/messages':
        return groupPage!(uri);
      case '/v1/sessions/s/messages':
        return json({'messages': messages, 'active_turn': active});
      case '/v1/sessions/other/messages':
        return json({
          'messages': [
            {...user, 'message_id': 'second', 'text': '另一条'}
          ]
        });
      case '/v1/sessions/s/turns':
        inputs.add(jsonDecode(body) as Map<String, dynamic>);
        return sendTurn();
      case '/v1/turns/t/resume':
        return resume();
      case '/v1/turns/t/retry':
        return retry();
      case '/v1/turns/t/stop':
        return stop();
      default:
        throw StateError('未知请求 $uri');
    }
  }
}

Future<void> openChat(WidgetTester tester, ChatServer server) async {
  final api = LingApi(baseUrl: 'http://localhost', client: server);
  addTearDown(api.dispose);
  await tester.pumpWidget(MaterialApp(
      home: ChatScreen(api: api, auth: auth, onSignOut: () async {})));
  await tester.pumpAndSettle();
}

// 将 HTTP 流的 onDone 交回事件循环，再刷新 Flutter 的模拟时钟。
Future<void> flushStream(WidgetTester tester) async {
  await tester.runAsync(() => Future<void>.delayed(Duration.zero));
  await tester.pump();
}

Future<void> send(WidgetTester tester) async {
  await tester.enterText(find.byType(TextField), '在吗');
  await tester.tap(find.byTooltip('发送'));
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 200));
  await flushStream(tester);
}

void main() {
  const platform = {
    'session_id': 'other',
    'channel': 'onebot',
    'display_name': '读书群'
  };

  testWidgets('优先可聊会话，切到平台只能读，切回仍有原草稿', (tester) async {
    final server = ChatServer()
      ..sessions = [
        platform,
        {'session_id': 's', 'title': '当前会话', 'channel': 'web'},
      ];
    await openChat(tester, server);
    expect(server.calls.last, contains('/sessions/s/messages'));
    await tester.enterText(find.byType(TextField), '还没发出去');
    Future<void> choose(String name) async {
      tester.state<ScaffoldState>(find.byType(Scaffold)).openDrawer();
      await tester.pumpAndSettle();
      await tester.tap(find.text(name));
      await tester.pumpAndSettle();
    }

    await choose('读书群');
    expect(find.text('另一条'), findsOneWidget);
    expect(find.byTooltip('发送'), findsNothing);
    expect(find.byType(TextField), findsNothing);
    await choose('当前会话');
    expect(find.text('还没发出去'), findsOneWidget);
    expect(server.inputs, isEmpty);
  });

  testWidgets('同群两号按群目录读取，分页显示原接入，保留两份同文收件且不发送', (tester) async {
    final server = ChatServer()
      ..sessions = [
        {...platform, 'group_id': 'g', 'group_source_count': 2}
      ]
      ..groupPage = (uri) => json({
            'messages': [
              if (uri.queryParameters['before'] == 'rev.cursor')
                {
                  ...user,
                  'message_id': 'early',
                  'receiver': '100002',
                  'text': '以前的消息',
                  'history_only': true
                }
              else ...[
                {
                  ...user,
                  'message_id': 'first',
                  'receiver': '100001',
                  'sender_name': '河畔',
                  'sequence': 100
                },
                {
                  ...user,
                  'message_id': 'second',
                  'receiver': '100002',
                  'record_only': true
                },
              ]
            ],
            if (!uri.queryParameters.containsKey('before'))
              'next_before': 'rev.cursor',
            'active_turn': {'turn_id': 't', 'attempt': 6, 'state': 'streaming'},
          });
    await openChat(tester, server);
    expect(server.calls.last, startsWith('GET /v1/groups/g/messages?'));
    expect(find.text('在吗'), findsNWidgets(2));
    final first = find.text('河畔 · 账号 100001 · 接收');
    final second = find.text('账号 100002 · 仅留档');
    expect(tester.getTopLeft(first).dy, lessThan(tester.getTopLeft(second).dy));
    expect(find.byType(TextField), findsNothing);
    expect(find.byTooltip('停止生成'), findsNothing);
    await tester.tap(find.text('查看更早的群消息'));
    await tester.pumpAndSettle();
    expect(server.calls.last, contains('before=rev.cursor'));
    expect(find.text('以前的消息'), findsOneWidget);
    expect(find.text('账号 100002 · 历史补档'), findsOneWidget);
    expect(find.text('查看更早的群消息'), findsNothing);
    expect(server.calls.where((c) => !c.startsWith('GET ')), isEmpty);
    expect(server.calls.where((c) => c.contains('/sessions/other/')), isEmpty);
  });

  testWidgets('群发言按回执标注，缺失平台字段也不当作可发送的普通窗口', (tester) async {
    tester.view.physicalSize = const Size(375, 740);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final server = ChatServer()
      ..sessions = [
        {'session_id': 'other', 'group_id': 'g', 'title': '一起读书'}
      ]
      ..groupPage = (_) => json({
            'messages': [
              {
                ...user,
                'role': 'actor',
                'message_id': 'a',
                'receiver': '100001'
              },
              {
                ...user,
                'role': 'actor',
                'message_id': 'b',
                'receiver': '100002',
                'delivery_confirmed_at': '2026-01-01T12:34:56Z'
              },
              {
                ...user,
                'message_id': 'c',
                'receiver': '100002',
                'text': '撤回前的字样',
                'retracted_at': '2026-01-01T12:35:00Z'
              },
            ],
          });
    await openChat(tester, server);
    expect(find.text('账号 100001 · 发出未确认'), findsOneWidget);
    expect(find.text('账号 100002 · 已确认发出'), findsOneWidget);
    expect(find.text('消息已撤回'), findsOneWidget);
    expect(find.text('撤回前的字样'), findsNothing);
    expect(find.byType(TextField), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('群来源变化时清空旧页，刷新重读第一屏，不绕回原账号', (tester) async {
    var reads = 0;
    final server = ChatServer()
      ..sessions = [
        {...platform, 'group_id': 'g'}
      ]
      ..groupPage = (uri) {
        reads++;
        if (uri.queryParameters.containsKey('before')) return json({}, 404);
        return json({
          'messages': [
            {
              ...user,
              'text': reads == 1 ? '先前的原件' : '再次授权可读',
              'receiver': '100001'
            },
          ],
          'next_before': 'rev.cursor',
        });
      };
    await openChat(tester, server);
    expect(find.text('先前的原件'), findsOneWidget);
    await tester.tap(find.text('查看更早的群消息'));
    await tester.pumpAndSettle();
    expect(find.text('先前的原件'), findsNothing);
    expect(find.text('另一条'), findsNothing);
    await tester.tap(find.byTooltip('刷新群记录'));
    await tester.pumpAndSettle();
    expect(find.text('再次授权可读'), findsOneWidget);
    expect(server.calls.last, isNot(contains('before=')));
    expect(server.calls.where((c) => c.contains('/sessions/other/')), isEmpty);
  });

  testWidgets('全是平台会话时可以查看历史并主动新建对话', (tester) async {
    final server = ChatServer()..sessions = [platform];
    await openChat(tester, server);
    expect(find.text('另一条'), findsOneWidget);
    expect(find.byType(TextField), findsNothing);
    expect(server.calls.where((c) => c.startsWith('POST')), isEmpty);
    await tester.tap(find.text('新建对话'));
    await tester.pumpAndSettle();
    expect(find.byType(TextField), findsOneWidget);
    expect(server.calls.last, contains('/sessions/s/messages'));
    expect(
        server.calls.where((c) => c.startsWith('POST')), ['POST /v1/sessions']);
  });

  testWidgets('只收信的会话不续传和停止平台轮次', (tester) async {
    final server = ChatServer()
      ..sessions = [
        {'session_id': 's', 'receive_only': true}
      ]
      ..active = {'turn_id': 't', 'attempt': 6, 'state': 'streaming'};
    await openChat(tester, server);
    expect(find.byType(TextField), findsNothing);
    expect(find.byTooltip('停止生成'), findsNothing);
    expect(server.calls.where((c) => c.contains('/turns')), isEmpty);
  });

  for (final event in ['turn.checking', 'turn.resumed']) {
    testWidgets('$event 按原轮核对，不重发、不拼接旧尝试', (tester) async {
      final pending = StreamController<List<int>>();
      final server = ChatServer();
      server.sendTurn = () => stream(
          frame('turn.started', 4, {'replayed': true}) +
              delta(4, '半句') +
              delta(3, '旧字') +
              frame('turn.failed', 3, {'retriable': true}) +
              frame(event, 4, {'complete': false}));
      server.resume = () => http.StreamedResponse(pending.stream, 200);
      await openChat(tester, server);
      await send(tester);
      expect(
          server.calls, contains('GET /v1/turns/t/resume?attempt=4&since=0'));
      expect(find.text('在吗'), findsOneWidget);
      expect(find.text('半句'), findsOneWidget);
      expect(find.textContaining('核对'), findsWidgets);
      expect(find.text('重试'), findsNothing);
      server.messages = [user];
      pending.add(utf8.encode(
          frame('turn.resumed', 4, {'complete': true, 'from': 0}) +
              delta(4, '整', 1) +
              delta(4, '整', 1) +
              delta(4, '句', 2) +
              frame('turn.finished', 3, {'state': 'failed'}) +
              frame('turn.finished', 4, {'state': 'completed'})));
      unawaited(pending.close());
      await tester.pumpAndSettle();
      expect(find.text('整句'), findsOneWidget);
      expect(find.text('在吗'), findsOneWidget);
      expect(find.byTooltip('发送'), findsOneWidget);
      expect(server.inputs.single['text'], '在吗');
      expect(server.inputs.single['client_turn_id'], isNotEmpty);
      expect(server.calls.where((c) => c.startsWith('POST ')), hasLength(1));
    });
  }

  testWidgets('重试取服务端实际尝试，旧终态不能覆盖，第二次被拒保留消息', (tester) async {
    var retries = 0;
    final server = ChatServer();
    server.sendTurn = () => stream(started(3) +
        frame('turn.stopped', 3, {'text': '初稿', 'retriable': true}));
    server.retry = () => ++retries == 1
        ? stream(frame('turn.started', 5) +
            frame('turn.completed', 3) +
            frame('turn.failed', 5, {'text': '新稿', 'retriable': true}))
        : conflict();
    await openChat(tester, server);
    await send(tester);
    expect(find.text('初稿'), findsOneWidget);
    await tester.tap(find.text('重试'));
    await tester.pumpAndSettle();
    expect(find.text('新稿'), findsOneWidget);
    await tester.tap(find.text('重试'));
    await tester.pumpAndSettle();
    expect(server.calls.where((c) => c.contains('/retry')), [
      'POST /v1/turns/t/retry?attempt=3',
      'POST /v1/turns/t/retry?attempt=5',
    ]);
    expect(find.text('新稿'), findsOneWidget);
    expect(find.text('在吗'), findsOneWidget);
    expect(find.textContaining('拒绝'), findsOneWidget);
    expect(find.textContaining('尝试已过期'), findsOneWidget);
    expect(find.text('重试'), findsNothing);
  });

  for (final state in [
    'stopping',
    'stopped',
    'completed',
    'failed',
    'unknown',
    'rejected'
  ]) {
    testWidgets('停止回执 $state 不丢半句、不假定已停', (tester) async {
      final live = StreamController<List<int>>();
      live.add(utf8.encode(started(7) + delta(7, '半句')));
      final server = ChatServer();
      server.sendTurn = () => http.StreamedResponse(live.stream, 200);
      server.stop = () => state == 'rejected'
          ? conflict()
          : json({'turn_id': 't', 'attempt': 7, 'state': state});
      server.resume = () => stream(
          frame('turn.finished', 7, {'state': 'stopped', 'retriable': false}));
      await openChat(tester, server);
      await send(tester);
      await tester.tap(find.byTooltip('停止生成'));
      await tester.pump();
      expect(server.calls, contains('POST /v1/turns/t/stop?attempt=7'));
      expect(find.text('半句'), findsOneWidget);
      if (state == 'stopping') {
        expect(find.textContaining('正在停止'), findsWidgets);
        expect(find.text('已停止'), findsNothing);
      } else if (state == 'unknown' || state == 'rejected') {
        expect(find.textContaining(state == 'unknown' ? '确认' : '拒绝'),
            findsWidgets);
        expect(find.text('已停止'), findsNothing);
        live.add(utf8.encode(frame('turn.completed', 7)));
      }
      unawaited(live.close());
      await flushStream(tester);
      await tester.pumpAndSettle();
      if (state == 'stopping') {
        expect(
            server.calls, contains('GET /v1/turns/t/resume?attempt=7&since=0'));
        expect(find.text('重试'), findsNothing);
      }
      if (state == 'stopped' || state == 'stopping') {
        expect(find.text('已停止'), findsWidgets);
      } else if (state == 'failed') {
        expect(find.text('失败'), findsWidgets);
      } else {
        expect(find.text('已停止'), findsNothing);
        expect(find.text('失败'), findsNothing);
      }
      expect(find.text('半句'), findsOneWidget);
      expect(find.byTooltip('发送'), findsOneWidget);
    });
  }

  testWidgets('无终态异常断流后从零取快照，下一次按游标查，重复序号只显示一次', (tester) async {
    final server = ChatServer();
    var calls = 0;
    final live = StreamController<List<int>>();
    server.sendTurn = () => http.StreamedResponse(live.stream, 200);
    server.resume = () => stream(++calls == 1
        ? frame('turn.resumed', 2,
                {'state': 'streaming', 'complete': true, 'from': 0}) +
            delta(2, '完整', 1) +
            delta(2, '完整', 1)
        : frame('turn.resumed', 2,
                {'state': 'completed', 'complete': true, 'from': 1}) +
            delta(2, '答复', 2) +
            frame('turn.finished', 2, {'state': 'completed'}));
    await openChat(tester, server);
    live.add(utf8.encode(started(2) + delta(2, '完')));
    await send(tester);
    live.addError(http.ClientException('离线'));
    unawaited(live.close());
    await flushStream(tester);
    await flushStream(tester);
    await tester.pump(const Duration(seconds: 2));
    await flushStream(tester);
    await tester.pumpAndSettle();
    expect(server.calls.where((c) => c.contains('/resume')), [
      'GET /v1/turns/t/resume?attempt=2&since=0',
      'GET /v1/turns/t/resume?attempt=2&since=1',
    ]);
    expect(find.text('完整答复'), findsOneWidget);
    expect(find.text('失败'), findsNothing);
    expect(server.inputs, hasLength(1));
  });

  testWidgets('旧版无尝试号，停止超时只切换只读查询，沉默以外的延期单独展示', (tester) async {
    final live = StreamController<List<int>>();
    final server = ChatServer();
    server.sendTurn = () => http.StreamedResponse(live.stream, 200);
    server.stop = () => json({'turn_id': 't', 'state': 'stopping'});
    server.resume = () => stream(
        frame('turn.deferred', null, {'applied_seconds': 30}) +
            frame('turn.finished', null, {'state': 'completed'}));
    await openChat(tester, server);
    live.add(utf8.encode(started(null)));
    await send(tester);
    await tester.tap(find.byTooltip('停止生成'));
    await tester.pump();
    await tester.pump(const Duration(seconds: 6));
    await flushStream(tester);
    unawaited(live.close());
    await tester.pumpAndSettle();
    expect(server.calls, contains('POST /v1/turns/t/stop'));
    expect(server.calls, contains('GET /v1/turns/t/resume?since=0'));
    expect(find.textContaining('等会儿'), findsOneWidget);
    expect(find.text('已停止'), findsNothing);
    expect(find.text('在吗'), findsOneWidget);
  });

  testWidgets('同一请求重放不重复输入，过期尝试被替换时不留可重试项', (tester) async {
    final server = ChatServer();
    server.messages = [user];
    server.sendTurn = () => stream(started(3) +
        delta(3, '旧草稿') +
        frame('turn.stopped', 3, {'superseded': true}));
    await openChat(tester, server);
    await send(tester);
    expect(find.text('在吗'), findsOneWidget);
    expect(find.text('重试'), findsNothing);
    expect(find.text('旧草稿'), findsNothing);
    expect(find.textContaining('替换'), findsOneWidget);
  });

  testWidgets('未收到开始事件时保留原输入，不擅自宣布失败或重发', (tester) async {
    final server = ChatServer();
    server.sendTurn = () => stream('');
    await openChat(tester, server);
    await send(tester);
    expect(find.text('在吗'), findsOneWidget);
    expect(find.textContaining('确认'), findsWidgets);
    expect(find.text('失败'), findsNothing);
    expect(find.text('重试'), findsNothing);
    expect(server.inputs, hasLength(1));
  });

  for (final broken in [true, false]) {
    testWidgets('首帧前断开只按本次请求号与真实历史合并，断流=$broken', (tester) async {
      final server = ChatServer();
      server.sendTurn = () {
        server.messages = [
          {...user, 'client_turn_id': server.inputs.single['client_turn_id']},
        ];
        return broken
            ? http.StreamedResponse(
                Stream<List<int>>.error(Exception('连接中断')), 200)
            : stream('');
      };
      await openChat(tester, server);
      await send(tester);
      await tester.pumpAndSettle();
      expect(find.text('在吗'), findsOneWidget);
      expect(find.text('待核对'), findsNothing);
      expect(find.textContaining('尚未确认'), findsNothing);
      expect(find.text('已完成'), findsOneWidget);
      expect(server.inputs, hasLength(1));
    });
  }

  testWidgets('同文不同请求分别保留，稍后核对只回读不重发', (tester) async {
    final server = ChatServer();
    server.sendTurn = () => stream('');
    await openChat(tester, server);
    await send(tester);
    server.messages = [
      {...user, 'client_turn_id': 'other'}
    ];
    await tester.tap(find.text('核对'));
    await tester.pumpAndSettle();
    expect(find.text('在吗'), findsNWidgets(2));
    expect(find.text('待核对'), findsOneWidget);
    server.messages.add({
      ...user,
      'turn_id': 't2',
      'message_id': 'm2',
      'client_turn_id': server.inputs.single['client_turn_id'],
      'sequence': 2,
    });
    await tester.tap(find.text('核对'));
    await tester.pumpAndSettle();
    expect(find.text('在吗'), findsNWidgets(2));
    expect(find.text('已完成'), findsNWidgets(2));
    expect(find.text('核对'), findsNothing);
    expect(server.inputs, hasLength(1));
  });

  testWidgets('续传 409 有消息证据时按原尝试核对，禁重试仍生效', (tester) async {
    final server = ChatServer();
    server.sendTurn = () {
      server.messages = [
        user,
        {
          ...user,
          'message_id': 'reply',
          'role': 'actor',
          'text': '已确认',
          'attempt': 4,
          'sequence': 2
        }
      ];
      return stream(started(4) + delta(4, '半句') + frame('turn.checking', 4));
    };
    await openChat(tester, server);
    await send(tester);
    await flushStream(tester);
    await tester.pumpAndSettle();
    expect(find.text('已确认'), findsOneWidget);
    expect(find.text('半句'), findsNothing);
    expect(find.byTooltip('发送'), findsOneWidget);
    expect(find.text('重试'), findsNothing);
    expect(server.calls.where((c) => c.contains('/resume')), hasLength(1));
  });

  testWidgets('续传被拒时保留未决，手动核对继续查原尝试，禁止重试', (tester) async {
    final server = ChatServer();
    server.sendTurn = () => stream(started(8) + delta(8, '半句'));
    await openChat(tester, server);
    await send(tester);
    await flushStream(tester);
    await tester.pumpAndSettle();
    expect(find.text('半句'), findsOneWidget);
    expect(find.text('失败'), findsNothing);
    expect(find.text('重试'), findsNothing);
    server.resume = () => stream(frame('turn.snapshot', 8, {'text': '完整'}) +
        frame('turn.finished', 8, {'state': 'failed', 'retriable': false}));
    await tester.tap(find.text('核对'));
    await tester.pumpAndSettle();
    expect(find.text('完整'), findsOneWidget);
    expect(find.text('失败'), findsOneWidget);
    expect(find.text('重试'), findsNothing);
    expect(server.calls.where((c) => c.endsWith('/resume?attempt=8&since=0')),
        hasLength(2));
    expect(server.inputs, hasLength(1));
  });

  testWidgets('恢复活动轮次后使用已知尝试停止，切换窗口拒绝旧流和旧停止回执', (tester) async {
    final pending = StreamController<List<int>>();
    final stopping = StreamController<List<int>>();
    final server = ChatServer();
    server.active = {'turn_id': 't', 'attempt': 6, 'state': 'streaming'};
    server.resume = () => http.StreamedResponse(pending.stream, 200);
    server.stop = () => http.StreamedResponse(stopping.stream, 200);
    await openChat(tester, server);
    await tester.tap(find.byTooltip('停止生成'));
    await tester.pump();
    expect(server.calls, contains('POST /v1/turns/t/stop?attempt=6'));
    tester.state<ScaffoldState>(find.byType(Scaffold)).openDrawer();
    await tester.pumpAndSettle();
    await tester.tap(find.text('另一个会话'));
    await tester.pumpAndSettle();
    pending.add(utf8.encode(frame('turn.snapshot', 6, {'text': '其他窗口'}) +
        frame('turn.finished', 6, {'state': 'failed'})));
    stopping.add(utf8.encode(
        jsonEncode({'turn_id': 't', 'attempt': 6, 'state': 'stopped'})));
    unawaited(pending.close());
    unawaited(stopping.close());
    await flushStream(tester);
    await tester.pumpAndSettle();
    expect(find.text('另一条'), findsOneWidget);
    expect(find.text('其他窗口'), findsNothing);
    expect(find.text('重试'), findsNothing);
    expect(find.text('已停止'), findsNothing);
  });

  for (final confirmed in [true, false]) {
    testWidgets('自主撤回以原尝试回执为准，确认=$confirmed，旧历史不复活已撤回正文', (tester) async {
      final server = ChatServer();
      server.messages = [
        {
          ...user,
          'message_id': 'old',
          'role': 'actor',
          'turn_id': 'old',
          'text': '原回答'
        }
      ];
      server.sendTurn = () => stream(started(3) + frame('turn.checking', 3));
      final receipt = {
        'message_id': 'old',
        'state': 'recalled',
        'recalled_at': '2026-12-20T10:00:00Z'
      };
      server.resume = () => stream(frame('turn.finished', 2, {
            'state': 'completed',
            'decision': 'recall',
            'recall_result': receipt
          }) +
          frame('turn.finished', 3, {
            'state': 'completed',
            'decision': 'recall',
            if (confirmed) 'recall_result': receipt
          }));
      await openChat(tester, server);
      await send(tester);
      await flushStream(tester);
      await tester.pumpAndSettle();
      expect(find.text('原回答'), confirmed ? findsNothing : findsOneWidget);
      expect(find.text('消息已撤回'), confirmed ? findsOneWidget : findsNothing);
      expect(find.textContaining('确认撤回'),
          confirmed ? findsNothing : findsOneWidget);
      expect(find.textContaining('没有开口'), findsNothing);
    });
  }
}
