import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:ling_mobile/api/ling_api.dart';
import 'package:ling_mobile/main.dart';

class Account {
  Account({this.first = true, this.loseCheck = false});

  bool first;
  bool loseCheck;
  final paths = <String>[];
  final changes = <Map<String, dynamic>>[];

  Future<http.Response> respond(http.Request request) async {
    final path = request.url.path;
    paths.add(path);
    final login = path == '/v1/auth/login';
    if (!login) expect(request.headers['cookie'], 'ling_sid=example');
    http.Response json(Object body, {int status = 200}) =>
        http.Response.bytes(utf8.encode(jsonEncode(body)), status, headers: {
          'content-type': 'application/json',
          if (login) 'set-cookie': 'ling_sid=example; Path=/; HttpOnly',
        });
    switch (path) {
      case '/v1/auth/password':
        expect(request.method, 'POST');
        final values = jsonDecode(request.body) as Map<String, dynamic>;
        changes.add(values);
        if (values['current'] != 'initial-pass') {
          return json({
            'error': {'message': '当前密码不正确'}
          }, status: 401);
        }
        first = false;
        return http.Response('', 204);
      case '/v1/auth/login':
      case '/v1/auth/me':
        if (!first && loseCheck && !login) {
          loseCheck = false;
          throw http.ClientException('offline');
        }
        return json({
          'user': {
            'id': 'u',
            'username': 'guest',
            'subject_id': 's',
            'must_change_password': first,
          }
        });
      case '/v1/sessions':
        expect(first, isFalse);
        return json({
          'sessions': [
            {'session_id': 'chat', 'channel': 'web'}
          ]
        });
      case '/v1/sessions/chat/messages':
        return json({'messages': []});
      case '/v1/auth/logout':
        return http.Response('', 204);
    }
    throw StateError(path);
  }
}

Future<void> start(WidgetTester tester, Account account,
    {bool restore = false}) async {
  final api = LingApi(
      baseUrl: 'https://example.invalid', client: MockClient(account.respond));
  addTearDown(api.dispose);
  if (restore) await api.login('guest', 'initial-pass');
  await tester.pumpWidget(LingApp(api: api));
  await tester.pumpAndSettle();
  if (!restore) {
    await tester.enterText(find.byType(TextField).first, 'guest');
    await tester.enterText(find.byType(TextField).last, 'initial-pass');
    await tester.tap(find.text('登录'));
    await tester.pumpAndSettle();
  }
}

Future<void> change(WidgetTester tester, String current,
    {String confirm = 'different-pass'}) async {
  final fields = find.byType(TextField);
  await tester.enterText(fields.at(0), current);
  await tester.enterText(fields.at(1), 'different-pass');
  await tester.enterText(fields.at(2), confirm);
  await tester.ensureVisible(find.text('修改并继续'));
  await tester.tap(find.text('修改并继续'));
  await tester.pumpAndSettle();
}

void main() {
  for (final restore in [true, false]) {
    testWidgets('首次登录通过改密才读取历史，恢复已有登录=$restore', (tester) async {
      final account = Account();
      await start(tester, account, restore: restore);
      expect(find.text('设置新密码'), findsOneWidget);
      expect(account.paths, ['/v1/auth/login', if (restore) '/v1/auth/me']);
      await change(tester, 'initial-pass', confirm: 'other');
      expect(account.changes, isEmpty);
      await change(tester, 'incorrect');
      expect(find.text('当前密码不正确'), findsOneWidget);
      expect(account.paths, isNot(contains('/v1/sessions')));
      await change(tester, 'initial-pass');
      expect(account.changes.last,
          {'current': 'initial-pass', 'new': 'different-pass'});
      expect(account.paths.sublist(account.paths.length - 4), [
        '/v1/auth/password',
        '/v1/auth/me',
        '/v1/sessions',
        '/v1/sessions/chat/messages',
      ]);
      expect(find.byTooltip('发送'), findsOneWidget);
    });
  }

  testWidgets('改密成功后核对断线，只重读状态', (tester) async {
    final account = Account(loseCheck: true);
    await start(tester, account);
    await change(tester, 'initial-pass');
    expect(find.text('密码已修改'), findsOneWidget);
    expect(find.byType(TextField), findsNothing);
    expect(account.paths, isNot(contains('/v1/sessions')));
    await tester.tap(find.text('重新核对'));
    await tester.pumpAndSettle();
    expect(account.changes, hasLength(1));
    expect(find.byTooltip('发送'), findsOneWidget);
  });

  testWidgets('改密前可以登出，普通登录可以直接进入对话', (tester) async {
    final account = Account();
    await start(tester, account);
    await tester.tap(find.text('退出登录'));
    await tester.pumpAndSettle();
    expect(account.paths.last, '/v1/auth/logout');
    expect(find.text('登录'), findsOneWidget);
    account.first = false;
    await tester.enterText(find.byType(TextField).first, 'guest');
    await tester.enterText(find.byType(TextField).last, 'initial-pass');
    await tester.tap(find.text('登录'));
    await tester.pumpAndSettle();
    expect(find.byTooltip('发送'), findsOneWidget);
    expect(account.changes, isEmpty);
  });
}
