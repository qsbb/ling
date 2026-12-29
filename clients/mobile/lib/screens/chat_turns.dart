import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:flutter/foundation.dart';

import '../api/ling_api.dart';
import '../models/contracts.dart';

/// 一次发送或重试独立拥有实时流、续传游标与停止回执。
class _Turn {
  _Turn({this.id, this.attempt, this.inputId, this.retryFrom});

  String? id;
  int? attempt;
  final String? inputId;
  final int? retryFrom;
  bool accepted = false;
  bool checking = false;
  bool stopping = false;
  bool stopRequested = false;
  bool paused = false;
  bool deferred = false;
  bool? retriable;
  String text = '';
  int cursor = 0;
  int liveSequence = 0;
  String? replay;
  int failures = 0;
  DateTime? checkingSince;

  bool matches(String? turnId, int? number) =>
      (turnId == null || id == null || id == turnId) &&
      (number == null || attempt == null || attempt == number) &&
      (number == null || retryFrom == null || number > retryFrom!);
}

/// 每个打开的窗口只使用一个实例。切换窗口时终止本地订阅，不向服务端发停止。
class ChatTurns extends ChangeNotifier {
  ChatTurns(this.api, this.sessionId, {bool readOnly = false, this.groupId})
      : readOnly = readOnly || groupId != null;

  final LingApi api;
  final String sessionId;
  final String? groupId;
  final bool readOnly;
  String? _before;
  bool _readingGroup = false;
  bool get readingGroup => _readingGroup;
  bool get hasOlderGroupMessages => _before != null;
  final List<ChatMessage> messages = [];
  final Set<String> _recalled = {};
  // 消息页可能晚于终帧更新，避免把同一次尝试重新接回。
  final Map<String, int?> _settled = {};
  String? _notice;
  bool get _awaitingInput => messages.any((message) =>
      message.messageId.startsWith('local-user-') &&
      message.state == 'unknown');
  String? get notice => _notice ?? (_awaitingInput ? '尚未确认请求结果，请核对消息。' : null);
  TurnView? _retry;
  _Turn? _turn;
  StreamSubscription<ChatEvent>? _subscription;
  Timer? _timer;
  int _streamRevision = 0;
  int _pageRevision = 0;
  bool _disposed = false;

  bool get busy => _turn != null;
  bool get canRetry => !busy && _retry != null;
  bool get canCheck => _turn?.paused == true || (!busy && _awaitingInput);
  bool get canStop =>
      _turn?.accepted == true && !_turn!.stopRequested && !_turn!.stopping;
  String get partial => _turn?.text ?? '';
  String? get turnId => _turn?.id;
  String get state => switch (_turn) {
        null => '',
        _Turn(stopping: true) => 'stopping',
        _Turn(checking: true) => 'checking',
        _Turn(accepted: true) => 'streaming',
        _ => 'connecting',
      };

  bool _owns(_Turn turn) => !_disposed && identical(_turn, turn);

  void _cancelStream() {
    _streamRevision++;
    _timer?.cancel();
    _timer = null;
    unawaited(_subscription?.cancel());
    _subscription = null;
  }

  @override
  void dispose() {
    _disposed = true;
    _cancelStream();
    super.dispose();
  }

  void dismiss() {
    _retry = null;
    _notice = null;
    notifyListeners();
  }

  void _upsert(ChatMessage message) {
    if (message.recalled) _recalled.add(message.messageId);
    final index = messages.indexWhere((item) =>
        item.messageId == message.messageId ||
        (item.messageId.startsWith('local-user-') &&
            item.turnId == null &&
            item.state == 'unknown' &&
            message.role == 'user' &&
            message.turnId?.isNotEmpty == true &&
            message.clientTurnId != null &&
            item.clientTurnId == message.clientTurnId) ||
        (item.messageId.startsWith('local-') &&
            message.turnId != null &&
            item.turnId == message.turnId &&
            item.role == message.role &&
            (!item.isActor || item.attempt == message.attempt)));
    final visible =
        _recalled.contains(message.messageId) ? message.asRecalled() : message;
    if (index < 0) {
      messages.add(visible);
    } else {
      messages[index] = visible;
    }
  }

  Future<void> load({bool older = false}) async {
    if (groupId case final String group) {
      await _loadGroup(group, older);
      return;
    }
    final revision = ++_pageRevision;
    try {
      final page =
          await api.messages(sessionId).timeout(const Duration(seconds: 30));
      if (_disposed || revision != _pageRevision) return;
      final pending = _turn;
      for (final message in page.messages) {
        _upsert(message);
        if (pending != null &&
            pending.paused &&
            message.turnId == pending.id &&
            message.isActor &&
            message.attempt == pending.attempt &&
            isTerminalState(message.state)) {
          // 续传不可用时，只有精确匹配的已保存回复能替换本地半句。
          _settled[pending.id!] = pending.attempt;
          _turn = null;
          _notice = null;
        }
        if (_retry != null &&
            message.turnId == _retry!.turnId &&
            (message.recalled ||
                (message.isActor &&
                    (message.state == 'completed' ||
                        (message.attempt ?? 0) > (_retry?.attempt ?? 0))))) {
          _retry = null;
        }
      }
      final active = page.activeTurn;
      if (!readOnly &&
          active != null &&
          !isTerminalState(active.state) &&
          (!_settled.containsKey(active.turnId) ||
              (active.attempt ?? 0) > (_settled[active.turnId] ?? 0)) &&
          (!busy ||
              (pending?.paused == true &&
                  active.turnId == pending?.id &&
                  (active.attempt ?? 0) > (pending?.attempt ?? 0)))) {
        _retry = null;
        final turn = _Turn(id: active.turnId, attempt: active.attempt)
          ..accepted = true
          ..stopping = active.state == 'stopping';
        _turn = turn;
        _resume(turn);
      }
    } catch (_) {
      if (_disposed || revision != _pageRevision) return;
      _notice ??= '暂时无法读取消息，请稍后核对。';
    }
    notifyListeners();
  }

  // 群消息以服务端时间线为准。各窗口的序号不互通，不能按正文或序号去重。
  Future<void> _loadGroup(String group, bool older) async {
    if (_readingGroup || (older && _before == null)) return;
    _readingGroup = true;
    _notice = null;
    notifyListeners();
    try {
      final page = await api
          .groupMessages(group, before: older ? _before : null)
          .timeout(const Duration(seconds: 30));
      if (_disposed) return;
      if (!older) messages.clear();
      messages.insertAll(0, page.messages);
      _before = page.nextBefore;
    } catch (error) {
      if (_disposed) return;
      if (error is LingApiException && error.rejected) {
        messages.clear();
        _before = null;
        _notice = '群来源或查看权限已变化，请刷新群记录。';
      } else {
        _notice = '暂时无法读取群记录，请稍后重试。';
      }
    } finally {
      _readingGroup = false;
      if (!_disposed) notifyListeners();
    }
  }

  void send(String text) {
    if (readOnly || busy || text.isEmpty) return;
    final now = DateTime.now();
    final random = Random.secure();
    final key = base64UrlEncode(List.generate(16, (_) => random.nextInt(256)));
    final turn = _Turn(inputId: 'local-user-$key');
    messages.add(ChatMessage(
        messageId: turn.inputId!,
        clientTurnId: key,
        turnId: null,
        role: 'user',
        text: text,
        state: 'pending',
        sequence: 0,
        createdAt: now));
    _start(turn, api.send(sessionId, text, clientTurnId: key));
  }

  void retry() {
    final previous = _retry;
    if (busy || previous == null) return;
    _start(_Turn(id: previous.turnId, retryFrom: previous.attempt),
        api.retry(previous.turnId, attempt: previous.attempt));
  }

  void _start(_Turn turn, Stream<ChatEvent> stream) {
    _pageRevision++;
    _retry = null;
    _notice = null;
    _turn = turn;
    _listen(turn, stream, resuming: false);
    notifyListeners();
  }

  void _listen(_Turn turn, Stream<ChatEvent> stream, {required bool resuming}) {
    _cancelStream();
    final revision = _streamRevision;
    bool current() => _owns(turn) && revision == _streamRevision;
    void ended([Object? error]) {
      if (!current()) return;
      if (!turn.accepted) {
        final denied = error is LingApiException && error.rejected;
        final input = messages.indexWhere((m) => m.messageId == turn.inputId);
        if (input >= 0) {
          messages[input] =
              messages[input].withState(denied ? 'rejected' : 'unknown');
        }
        _turn = null;
        _notice = denied
            ? '${turn.inputId == null ? "重试" : "发送"}请求被拒绝。${error.message}'
            : input < 0
                ? '尚未确认请求结果，请核对消息。'
                : null;
        unawaited(load());
      } else if (!resuming) {
        _resume(turn);
      } else {
        if (turn.replay?.isNotEmpty == true) turn.text = turn.replay!;
        turn.replay = null;
        turn.failures = error == null ? 0 : turn.failures + 1;
        final rejected = error is LingApiException && error.rejected;
        final expired = DateTime.now().difference(turn.checkingSince!) >=
            const Duration(minutes: 10);
        if (rejected || turn.failures >= 3 || expired) {
          turn.paused = true;
          _notice = switch (error) {
            LingApiException(statusCode: 409) => '无法核对这次尝试，正在读取最新消息。',
            LingApiException(rejected: true) => '${error.message}。尚未确认本轮结果。',
            _ => '本轮结果待核对。',
          };
          unawaited(load());
        } else {
          _timer =
              Timer(Duration(seconds: 1 + turn.failures), () => _resume(turn));
        }
      }
      notifyListeners();
    }

    _subscription = stream.listen((event) {
      if (!current()) return;
      _event(turn, event, resuming: resuming);
    }, onError: ended, onDone: ended, cancelOnError: true);
  }

  void _event(_Turn turn, ChatEvent event, {required bool resuming}) {
    if ((event.name == 'turn.finished' &&
            turn.attempt != null &&
            event.attempt == null) ||
        !turn.matches(event.turnId, event.attempt) ||
        (event.data['attempt'] != null && event.attempt == null)) {
      return;
    }
    if (!turn.accepted) {
      if (event.name != 'turn.started' && event.name != 'turn.checking') return;
      turn.id ??= event.turnId;
      if (turn.id == null || turn.id!.isEmpty) return;
      turn.accepted = true;
      final input = messages.indexWhere((m) => m.messageId == turn.inputId);
      if (input >= 0) {
        final user = ChatMessage.fromEvent(event.data['user_message']);
        final original = messages[input];
        if (messages.any((m) => m.role == 'user' && m.turnId == turn.id)) {
          messages.removeAt(input);
        } else {
          messages[input] = original.withState('completed', turnId: turn.id);
        }
        if (user != null && user.turnId == turn.id && user.role == 'user') {
          _upsert(user);
        }
      }
    }
    turn.attempt ??= event.attempt;
    if (event.superseded) {
      _cancelStream();
      _settled[turn.id!] = turn.attempt;
      _turn = null;
      _notice = '本次尝试已被替换，正在读取最新消息。';
      unawaited(load());
    } else if (event.isTerminal) {
      final message = event.message;
      if (event.data['message'] != null && message == null) return;
      if (message != null &&
          (!message.isActor ||
              !turn.matches(message.turnId, message.attempt))) {
        return;
      }
      turn.attempt ??= message?.attempt;
      _finish(turn, event.terminalState!,
          event: event, retriable: event.retriable ?? turn.retriable);
      return;
    } else {
      switch (event.name) {
        case 'turn.started':
          turn.stopping |= event.state == 'stopping';
        case 'turn.checking':
          turn.checking = true;
        case 'turn.resumed':
          turn.checking = true;
          final header = event.resumeHeader;
          turn.stopping |= header.state == 'stopping';
          turn.retriable = header.retriable ?? turn.retriable;
          if (resuming && header.rebuild) {
            turn.replay = '';
            turn.cursor = 0;
          }
        case 'turn.snapshot':
          final snapshot = event.snapshot;
          if (snapshot == null) return;
          turn.replay = null;
          turn.text = snapshot;
        case 'turn.deferred':
          turn.deferred = true;
        case 'delta':
          if (turn.stopping && !resuming) return;
          final sequence = event.sequence;
          if (sequence != null) {
            if (sequence <= (resuming ? turn.cursor : turn.liveSequence)) {
              return;
            }
            if (resuming) {
              turn.cursor = sequence;
            } else {
              turn.liveSequence = sequence;
            }
          }
          if (turn.replay != null) {
            turn.replay = turn.replay! + event.delta;
          } else {
            turn.text += event.delta;
          }
        default:
          return;
      }
    }
    notifyListeners();
  }

  void _resume(_Turn turn) {
    if (!_owns(turn)) return;
    turn.checking = true;
    turn.checkingSince ??= DateTime.now();
    _listen(
        turn, api.resume(turn.id!, attempt: turn.attempt, since: turn.cursor),
        resuming: true);
    notifyListeners();
  }

  void check() {
    final turn = _turn;
    if (turn == null && _awaitingInput) {
      _notice = null;
      unawaited(load());
      return;
    }
    if (turn == null || !turn.paused) return;
    _notice = null;
    turn.paused = false;
    turn.failures = 0;
    turn.checkingSince = null;
    _resume(turn);
  }

  Future<void> stop() async {
    final turn = _turn;
    if (turn == null || !canStop) return;
    turn.stopRequested = true;
    notifyListeners();
    try {
      final receipt = await api.stop(turn.id!, attempt: turn.attempt);
      if (!_owns(turn)) return;
      turn.stopRequested = false;
      if ((turn.attempt != null && receipt.attempt == null) ||
          !turn.matches(receipt.turnId, receipt.attempt)) {
        _notice = '停止回执与本次请求不符，尚未确认停止。';
      } else if (isTerminalState(receipt.state)) {
        turn.attempt ??= receipt.attempt;
        _finish(turn, receipt.state, retriable: receipt.retriable);
        return;
      } else if (receipt.state == 'stopping') {
        turn.attempt ??= receipt.attempt;
        turn.stopping = true;
        if (!turn.checking) {
          _timer = Timer(const Duration(seconds: 5), () => _resume(turn));
        }
      } else {
        _notice = '尚未确认停止，继续接收本轮结果。';
      }
    } catch (error) {
      if (!_owns(turn)) return;
      turn.stopRequested = false;
      _notice = switch (error) {
        LingApiException(statusCode: 409) => '停止请求被拒绝，本次尝试已失效。',
        LingApiException(rejected: true) => '停止请求被拒绝。${error.message}',
        _ => '未能确认停止结果。',
      };
    }
    notifyListeners();
  }

  void _finish(_Turn turn, String state, {ChatEvent? event, bool? retriable}) {
    _cancelStream();
    _settled[turn.id!] = turn.attempt;
    _turn = null;
    final data = event?.data;
    final decision = data?['decision'];
    final message = event?.message;
    final partial = turn.replay?.isNotEmpty == true ? turn.replay! : turn.text;
    final text = (event?.delta.isNotEmpty == true ? event!.delta : partial);
    _notice = null;
    if (state == 'completed' && decision == 'recall') {
      final receipt = data?['recall_result'];
      if (receipt is Map<String, dynamic> &&
          receipt['state'] == 'recalled' &&
          receipt['message_id'] is String &&
          receipt['recalled_at'] is String &&
          DateTime.tryParse(receipt['recalled_at'] as String) != null) {
        final id = receipt['message_id'];
        final target =
            messages.indexWhere((m) => m.isActor && m.messageId == id);
        if (target >= 0) _upsert(messages[target].asRecalled());
      } else {
        _notice = '尚未确认撤回结果。';
      }
    } else if (message != null) {
      _upsert(message);
    } else if (state == 'completed' &&
        (turn.deferred ||
            decision == 'silence' ||
            decision == 'deferred_by_floor')) {
      if (turn.deferred) _notice = '她说等会儿再回。';
      if (decision == 'silence' && !turn.deferred) _notice = '她这次没有开口。';
    } else if (text.isNotEmpty) {
      _upsert(ChatMessage(
          messageId: 'local-actor-${messages.length}',
          turnId: turn.id,
          role: 'actor',
          text: text,
          state: state,
          sequence: 0,
          createdAt: DateTime.now(),
          attempt: turn.attempt));
    }
    if (state != 'completed') {
      _notice = state == 'stopped'
          ? '已停止'
          : event?.errorMessage ?? message?.failureReason ?? '生成失败';
      if (message?.recalled != true &&
          (retriable ?? (state == 'stopped' || turn.attempt == null))) {
        _retry = TurnView(
            turnId: turn.id!,
            state: state,
            attempt: turn.attempt,
            retriable: true);
      }
    }
    notifyListeners();
    unawaited(load());
  }
}
