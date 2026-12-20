import 'dart:async';
import 'dart:convert' show jsonDecode, jsonEncode, utf8;
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;

import 'chat_turn_test.dart'
    show ChatServer, flushStream, frame, json, openChat, send, started, stream;

void main() {
  final samples = jsonDecode(
      File('../../tests/fixtures/turn_receipts.json').readAsStringSync());
  String replay(String key) => (samples['resume'][key] as List)
      .map((event) =>
          'event: ${event['event']}\ndata: ${jsonEncode(event['data'])}\n\n')
      .join();
  String begin(String key) {
    final attempt = key == 'legacy' ? null : 2;
    return started(attempt) + frame('delta', attempt, {'text': '半句'});
  }

  for (final key in [
    'snapshot',
    'duplicate',
    'legacy',
    'deferred',
    'failed',
    'stopped',
    'missing',
    'invalid',
    'badError',
    'badMessage',
    'late',
    'truncated',
    'stopping',
  ]) {
    testWidgets('共用续传样本 $key 按原尝试读取，不访问管理日志', (tester) async {
      final server = ChatServer();
      final pending = [
        'missing',
        'invalid',
        'late',
        'truncated',
        'stopping',
        'badError',
        'badMessage'
      ].contains(key);
      var count = 0;
      server.sendTurn = () => stream(begin(key));
      server.resume = () {
        if (++count > 1) return stream(replay('snapshot'));
        if (key == 'badError' || key == 'badMessage') {
          return stream(frame('turn.finished', 2, {
            'state': 'failed',
            if (key == 'badError') 'error': {'retriable': 'no'},
            if (key == 'badMessage') 'message': {'role': 'actor'},
          }));
        }
        if (key == 'missing') {
          return stream(replay('missing') +
              frame('turn.finished', null, {'state': 'completed'}));
        }
        if (key == 'truncated') {
          final tail = frame('turn.finished', 2, {'state': 'failed'});
          return stream(replay(key) + tail.trimRight());
        }
        return stream(replay(key));
      };
      await openChat(tester, server);
      await send(tester);
      await flushStream(tester);
      if (pending) {
        expect(find.text('半句'), findsOneWidget);
        expect(find.byTooltip('停止生成'), findsOneWidget);
        expect(find.text('重试'), findsNothing);
        expect(find.textContaining(key == 'stopping' ? '正在停止' : '核对'),
            findsWidgets);
        await tester.pump(const Duration(seconds: 3));
        await flushStream(tester);
      }
      await tester.pumpAndSettle();
      expect(find.byTooltip('发送'), findsOneWidget);
      expect(server.inputs, hasLength(1));
      expect(
          server.calls.where((c) => c.contains('/resume')),
          List.filled(pending ? 2 : 1,
              'GET /v1/turns/t/resume?${key == 'legacy' ? '' : 'attempt=2&'}since=0'));
      expect(server.calls.any((c) => c.contains('/logs/')), isFalse);
      if (key == 'deferred') {
        expect(find.textContaining('等会儿再回'), findsOneWidget);
        expect(find.text('半句'), findsNothing);
      } else if (key == 'failed' || key == 'stopped') {
        expect(find.text('半句'), findsOneWidget);
        expect(find.text(key == 'failed' ? '失败' : '已停止'), findsWidgets);
        expect(find.text('重试'), findsOneWidget);
      } else {
        expect(find.text('完整答复'), findsOneWidget);
        expect(find.text('旧稿'), findsNothing);
        expect(find.text('失败'), findsNothing);
      }
    });
  }

  for (final key in [
    'stopping',
    'stopped',
    'failed',
    'completed',
    'legacy',
    'missing',
    'invalid',
    'late',
    'conflict',
    'denied',
    'unbound',
    'badSignal',
    'full',
    'partial',
    'unknown',
  ]) {
    testWidgets('共用停止样本 $key 以匹配的回执收尾', (tester) async {
      final live = StreamController<List<int>>();
      live.add(utf8.encode(begin(key)));
      final server = ChatServer();
      server.sendTurn = () => http.StreamedResponse(live.stream, 200);
      server.stop = () => switch (key) {
            'conflict' => json({}, 409),
            'denied' => json({}, 403),
            'unbound' => json(samples['stop']['legacy']),
            // A diagnostic count cannot confirm a turn state on a chat device.
            'full' || 'partial' || 'unknown' => json({
                'turn_id': 't',
                'attempt': 2,
                ...samples['phases'][key] as Map,
              }),
            'badSignal' => json(
                {...samples['stop']['stopped'] as Map, 'was_running': 'true'}),
            _ => json(samples['stop'][key]),
          };
      server.resume = () => stream(replay('stopped'));
      await openChat(tester, server);
      await send(tester);
      await tester.tap(find.byTooltip('停止生成'));
      await tester.pump();
      expect(
          server.calls,
          contains(key == 'legacy'
              ? 'POST /v1/turns/t/stop'
              : 'POST /v1/turns/t/stop?attempt=2'));
      if (key == 'stopping') {
        expect(find.textContaining('正在停止'), findsWidgets);
        expect(find.text('已停止'), findsNothing);
      }
      if ([
        'missing',
        'invalid',
        'late',
        'conflict',
        'denied',
        'unbound',
        'badSignal',
        'full',
        'partial',
        'unknown',
      ].contains(key)) {
        final detail = switch (key) {
          'conflict' => '尝试已失效',
          'denied' => '请求被拒绝',
          _ => '确认',
        };
        expect(find.textContaining(detail), findsWidgets);
        expect(find.byTooltip('停止生成'), findsOneWidget);
        live.add(utf8.encode(frame('turn.completed', 2)));
      }
      unawaited(live.close());
      await flushStream(tester);
      await tester.pumpAndSettle();
      expect(find.byTooltip('发送'), findsOneWidget);
      expect(find.text('半句'), findsOneWidget);
      expect(find.text('失败'), key == 'failed' ? findsWidgets : findsNothing);
      expect(
          find.text('已停止'),
          ['stopped', 'stopping', 'legacy'].contains(key)
              ? findsWidgets
              : findsNothing);
      expect(server.calls.any((c) => c.contains('/logs/')), isFalse);
    });
  }
}
