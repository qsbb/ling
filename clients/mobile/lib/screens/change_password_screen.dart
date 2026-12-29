import 'package:flutter/material.dart';

import '../api/ling_api.dart';
import '../models/contracts.dart';

class ChangePasswordScreen extends StatefulWidget {
  const ChangePasswordScreen({
    super.key,
    required this.api,
    required this.onVerified,
    required this.onSignOut,
  });

  final LingApi api;
  final ValueChanged<AuthState?> onVerified;
  final Future<void> Function() onSignOut;

  @override
  State<ChangePasswordScreen> createState() => _ChangePasswordScreenState();
}

class _ChangePasswordScreenState extends State<ChangePasswordScreen> {
  final _current = TextEditingController();
  final _next = TextEditingController();
  final _confirm = TextEditingController();
  bool _pending = false;
  bool _changed = false;
  String? _error;

  @override
  void dispose() {
    _current.dispose();
    _next.dispose();
    _confirm.dispose();
    super.dispose();
  }

  Future<void> _submit() async {
    if (_pending) return;
    if (!_changed) {
      final next = _next.text;
      final error = _current.text.isEmpty
          ? '请填写当前密码'
          : next.runes.length < 8
              ? '新密码至少需要 8 个字符'
              : next == _current.text
                  ? '新密码不能与当前密码相同'
                  : next != _confirm.text
                      ? '两次填写的新密码不一致'
                      : null;
      if (error != null) {
        setState(() => _error = error);
        return;
      }
    }
    setState(() {
      _pending = true;
      _error = null;
    });
    try {
      if (!_changed) {
        await widget.api.changePassword(_current.text, _next.text);
        if (!mounted) return;
        _current.clear();
        _next.clear();
        _confirm.clear();
        setState(() => _changed = true);
      }
      // A lost verification response should only retry the read.
      final auth = await widget.api.me();
      if (!mounted) return;
      if (auth?.mustChangePassword == true) {
        setState(() {
          _changed = false;
          _error = '账号仍要求改密，请核对当前密码。';
        });
      } else {
        widget.onVerified(auth);
      }
    } on LingApiException catch (e) {
      if (mounted) setState(() => _error = e.message);
    } catch (_) {
      if (mounted) {
        setState(() => _error = _changed ? '暂时无法核对登录状态。' : '未能确认修改结果，请检查连接。');
      }
    } finally {
      if (mounted) setState(() => _pending = false);
    }
  }

  Widget _field(TextEditingController controller, String label,
          {bool last = false}) =>
      Padding(
        padding: const EdgeInsets.only(bottom: 12),
        child: TextField(
          controller: controller,
          enabled: !_pending,
          obscureText: true,
          autocorrect: false,
          enableSuggestions: false,
          decoration: InputDecoration(
              labelText: label, border: const OutlineInputBorder()),
          textInputAction: last ? TextInputAction.done : TextInputAction.next,
          onSubmitted: last ? (_) => _submit() : null,
        ),
      );

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: SingleChildScrollView(
            padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 32),
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 420),
              child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Text(_changed ? '密码已修改' : '设置新密码',
                        style: Theme.of(context).textTheme.headlineSmall),
                    const SizedBox(height: 8),
                    Text(_changed
                        ? '核对登录状态后继续对话。'
                        : '首次登录需要更换初始密码。新密码至少 8 个字符，修改后其他设备需要重新登录。'),
                    const SizedBox(height: 24),
                    if (!_changed) ...[
                      _field(_current, '当前密码'),
                      _field(_next, '新密码'),
                      _field(_confirm, '确认新密码', last: true),
                    ],
                    if (_error != null)
                      Padding(
                        padding: const EdgeInsets.only(bottom: 12),
                        child: Text(_error!,
                            style: TextStyle(
                                color: Theme.of(context).colorScheme.error)),
                      ),
                    FilledButton(
                      onPressed: _pending ? null : _submit,
                      child: Text(_pending
                          ? '请稍候…'
                          : _changed
                              ? '重新核对'
                              : '修改并继续'),
                    ),
                    TextButton(
                        onPressed: _pending ? null : widget.onSignOut,
                        child: const Text('退出登录')),
                  ]),
            ),
          ),
        ),
      ),
    );
  }
}
