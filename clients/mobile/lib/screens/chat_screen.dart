import 'dart:async';

import 'package:flutter/material.dart';

import '../api/ling_api.dart';
import '../models/contracts.dart';
import '../widgets/message_bubble.dart';
import '../widgets/test_mode_banner.dart';
import 'chat_turns.dart';

/// 聊天主界面：首屏直接可聊。
///
/// 权威历史来自服务端；流式增量只用于即时展示，刷新即重建。
class ChatScreen extends StatefulWidget {
  const ChatScreen({
    super.key,
    required this.api,
    required this.auth,
    required this.onSignOut,
  });

  final LingApi api;
  final AuthState auth;
  final Future<void> Function() onSignOut;

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen> {
  final _input = TextEditingController();
  final _scroll = ScrollController();

  List<ChatSession> _sessions = const [];
  ChatSession? _currentSession;
  final _drafts = <String, TextEditingValue>{};
  ChatTurns? _chat;
  bool _loading = true;
  String? _error;

  @override
  void initState() {
    super.initState();
    unawaited(_bootstrap());
  }

  @override
  void dispose() {
    _chat?.dispose();
    _input.dispose();
    _scroll.dispose();
    super.dispose();
  }

  Future<void> _bootstrap() async {
    try {
      var sessions = await widget.api.sessions();
      if (!mounted) return;
      if (sessions.isEmpty) {
        sessions = [await widget.api.createSession()];
        if (!mounted) return;
      }
      _sessions = sessions;
      await _switchSession(sessions.firstWhere((item) => item.canChat,
          orElse: () => sessions.first));
    } catch (_) {
      if (mounted) {
        setState(() {
          _error = '无法读取会话，请稍后再试。';
          _loading = false;
        });
      }
    }
  }

  void _refresh() {
    if (!mounted) return;
    setState(() {});
    if (_chat?.groupId == null) _scrollToBottom();
  }

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_scroll.hasClients) {
        _scroll.animateTo(
          _scroll.position.maxScrollExtent,
          duration: const Duration(milliseconds: 180),
          curve: Curves.easeOut,
        );
      }
    });
  }

  Future<void> _switchSession(ChatSession session) async {
    final previous = _currentSession;
    if (previous?.sessionId == session.sessionId &&
        previous?.groupId == session.groupId) {
      return;
    }
    if (previous != null && previous.canChat && _input.text.isNotEmpty) {
      _drafts[previous.sessionId] =
          _input.value.copyWith(composing: TextRange.empty);
    }
    _chat?.dispose();
    _input.value = _drafts.remove(session.sessionId) ?? TextEditingValue.empty;
    final chat = ChatTurns(widget.api, session.sessionId,
        readOnly: !session.canChat, groupId: session.groupId)
      ..addListener(_refresh);
    setState(() {
      _loading = true;
      _error = null;
      _currentSession = session;
      _chat = chat;
    });
    await chat.load();
    if (mounted && _chat == chat) setState(() => _loading = false);
  }

  Future<void> _createSession() async {
    final current = _chat;
    try {
      final created = await widget.api.createSession();
      if (!mounted || current != _chat) return;
      _sessions = [created, ..._sessions];
      await _switchSession(created);
    } catch (_) {
      if (mounted && current == _chat) setState(() => _error = '未能新建对话。');
    }
  }

  void _send() {
    final chat = _chat;
    final text = _input.text.trim();
    if (chat == null || chat.readOnly || chat.busy || text.isEmpty) return;
    chat.send(text);
    _input.clear();
  }

  @override
  Widget build(BuildContext context) {
    final chat = _chat;
    final notice = _error ?? chat?.notice;
    final messages = chat?.messages ?? const <ChatMessage>[];
    final partial = chat?.partial ?? '';
    final group = chat?.groupId != null;
    return Scaffold(
      appBar: AppBar(
        title: Text(group ? _currentSession!.title : 'ling',
            maxLines: 1, overflow: TextOverflow.ellipsis),
        actions: [
          if (group)
            IconButton(
              tooltip: '刷新群记录',
              onPressed: chat!.readingGroup ? null : () => chat.load(),
              icon: const Icon(Icons.refresh),
            ),
          IconButton(
            tooltip: '新建对话',
            onPressed: _createSession,
            icon: const Icon(Icons.add_comment_outlined),
          ),
          IconButton(
            tooltip: '退出',
            onPressed: () => unawaited(widget.onSignOut()),
            icon: const Icon(Icons.logout),
          ),
        ],
      ),
      drawer: Drawer(
        child: SafeArea(
          child: ListView(
            children: [
              const ListTile(title: Text('我的会话'), dense: true),
              ..._sessions.map(
                (session) => ListTile(
                  selected: session.sessionId == _currentSession?.sessionId &&
                      session.groupId == _currentSession?.groupId,
                  title: Text(session.title,
                      maxLines: 1, overflow: TextOverflow.ellipsis),
                  subtitle: Text(session.canChat
                      ? '${session.messageCount} 条'
                      : session.readOnlyReason),
                  onTap: () {
                    Navigator.of(context).pop();
                    unawaited(_switchSession(session));
                  },
                ),
              ),
            ],
          ),
        ),
      ),
      body: SafeArea(
        child: Column(
          children: [
            if (widget.auth.testMode) const TestModeBanner(),
            if (notice != null ||
                chat?.canRetry == true ||
                chat?.canCheck == true)
              MaterialBanner(
                content: Text(notice ?? '本轮结果'),
                actions: [
                  if (chat != null && chat.canRetry)
                    TextButton(onPressed: chat.retry, child: const Text('重试')),
                  if (chat != null && chat.canCheck)
                    TextButton(onPressed: chat.check, child: const Text('核对')),
                  if (notice != null && chat?.canCheck != true)
                    TextButton(
                      onPressed: () {
                        setState(() => _error = null);
                        chat?.dismiss();
                      },
                      child: const Text('知道了'),
                    ),
                ],
              ),
            if (_loading)
              const Expanded(child: Center(child: CircularProgressIndicator()))
            else if (group)
              Expanded(child: _groupHistory(chat!))
            else
              Expanded(
                child: ListView.builder(
                  controller: _scroll,
                  padding: const EdgeInsets.fromLTRB(12, 12, 12, 4),
                  itemCount: messages.length + (partial.isEmpty ? 0 : 1),
                  itemBuilder: (context, index) {
                    if (index >= messages.length) {
                      return MessageBubble(
                        message: ChatMessage(
                          messageId: 'streaming',
                          turnId: chat?.turnId,
                          role: 'actor',
                          text: partial,
                          state: chat!.state,
                          sequence: 1 << 30,
                          createdAt: DateTime.now(),
                        ),
                      );
                    }
                    return MessageBubble(message: messages[index]);
                  },
                ),
              ),
            _composer(),
          ],
        ),
      ),
    );
  }

  Widget _groupHistory(ChatTurns chat) {
    final messages = chat.messages;
    if (messages.isEmpty) {
      return Center(
          child: chat.readingGroup
              ? const CircularProgressIndicator()
              : const Text('暂无可查看的群记录'));
    }
    // 新消息位于底端，向前翻页时保持正在阅读的气泡位置。
    return ListView.builder(
      key: ValueKey(chat.groupId),
      reverse: true,
      padding: const EdgeInsets.fromLTRB(12, 12, 12, 4),
      itemCount: messages.length + (chat.hasOlderGroupMessages ? 1 : 0),
      itemBuilder: (context, index) {
        if (index == messages.length) {
          return Center(
            child: TextButton(
              onPressed:
                  chat.readingGroup ? null : () => chat.load(older: true),
              child: Text(chat.readingGroup ? '正在读取…' : '查看更早的群消息'),
            ),
          );
        }
        return MessageBubble(
          message: messages[messages.length - index - 1],
          showSource: true,
        );
      },
    );
  }

  Widget _composer() {
    final chat = _chat;
    if (chat != null && chat.readOnly) {
      return Padding(
        padding: const EdgeInsets.fromLTRB(16, 4, 12, 8),
        child: Row(
          children: [
            Expanded(child: Text(_currentSession!.readOnlyReason)),
            TextButton.icon(
              onPressed: _createSession,
              icon: const Icon(Icons.add_comment_outlined),
              label: const Text('新建对话'),
            ),
          ],
        ),
      );
    }
    final busy = chat?.busy == true;
    return Padding(
      padding: EdgeInsets.fromLTRB(
        12,
        4,
        12,
        8 + MediaQuery.of(context).padding.bottom * 0.2,
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.end,
        children: [
          Expanded(
            child: TextField(
              controller: _input,
              minLines: 1,
              maxLines: 5,
              textInputAction: TextInputAction.newline,
              decoration: InputDecoration(
                hintText: !busy
                    ? '说点什么吧'
                    : switch (chat!.state) {
                        'stopping' => '正在停止…',
                        'checking' => '正在核对…',
                        'streaming' => '正在回应…',
                        _ => '正在连接…',
                      },
                border: const OutlineInputBorder(),
                isDense: true,
              ),
            ),
          ),
          const SizedBox(width: 8),
          if (busy)
            IconButton.filledTonal(
              tooltip: '停止生成',
              onPressed: chat!.canStop ? chat.stop : null,
              icon: const Icon(Icons.stop),
            )
          else
            IconButton.filled(
              tooltip: '发送',
              onPressed: _loading || chat == null ? null : _send,
              icon: const Icon(Icons.arrow_upward),
            ),
        ],
      ),
    );
  }
}
