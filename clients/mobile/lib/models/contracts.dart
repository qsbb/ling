/// 与 Web 共享的契约对象（docs/API-WEB-V1.md）。
///
/// 不在这里加业务规则；只做解析与展示。
library;

class AuthState {
  const AuthState({
    required this.userId,
    required this.username,
    required this.displayName,
    required this.subjectId,
    required this.role,
    required this.configRevision,
    required this.testMode,
    this.mustChangePassword = false,
  });

  final String userId;
  final String username;
  final String displayName;
  final String subjectId;
  final String role;
  final int configRevision;
  final bool testMode;
  final bool mustChangePassword;

  factory AuthState.fromJson(Map<String, dynamic> json) {
    final user = json['user'] as Map<String, dynamic>;
    return AuthState(
      userId: user['id'] as String,
      username: user['username'] as String,
      displayName:
          user['display_name'] as String? ?? user['username'] as String,
      subjectId: user['subject_id'] as String,
      role: user['role'] as String? ?? 'member',
      configRevision: json['config_revision'] as int? ?? 0,
      testMode: json['test_mode'] as bool? ?? false,
      mustChangePassword: user['must_change_password'] == true,
    );
  }
}

class ChatSession {
  const ChatSession({
    required this.sessionId,
    required this.title,
    required this.messageCount,
    required this.updatedAt,
    required this.archived,
    this.channel = 'web',
    this.groupId,
    this.receiveOnly = false,
    this.sendUnavailableReason,
  });

  final String sessionId;
  final String title;
  final int messageCount;
  final DateTime updatedAt;
  final bool archived;
  final String channel;
  final String? groupId;
  final bool receiveOnly;
  final String? sendUnavailableReason;

  bool get canChat =>
      groupId == null &&
      channel == 'web' &&
      !archived &&
      !receiveOnly &&
      sendUnavailableReason == null;

  String get readOnlyReason {
    if (archived) return '已归档，仅可查看记录';
    if (groupId != null) return '群记录按账号标注，手机端仅可查看';
    if (receiveOnly) return '这个会话仅接收消息';
    if (channel != 'web') return '手机端仅可查看平台会话';
    return sendUnavailableReason ?? '仅可查看记录';
  }

  factory ChatSession.fromJson(Map<String, dynamic> json) => ChatSession(
        sessionId: json['session_id'] as String,
        title: json['display_name'] as String? ??
            json['title'] as String? ??
            '新的对话',
        channel: json['channel'] as String? ?? 'web',
        groupId: json['group_id'] as String?,
        receiveOnly: json['receive_only'] == true,
        sendUnavailableReason: json['send_unavailable_reason'] as String?,
        messageCount: json['message_count'] as int? ?? 0,
        updatedAt: DateTime.tryParse(json['updated_at'] as String? ?? '') ??
            DateTime.now(),
        archived: json['archived'] as bool? ?? false,
      );
}

int? _attempt(Object? value) => value is int && value > 0 ? value : null;

bool _hasValidAttempt(Map<String, dynamic> data) =>
    !data.containsKey('attempt') || _attempt(data['attempt']) != null;

bool isTerminalState(String? state) =>
    state == 'stopped' || state == 'completed' || state == 'failed';

String? turnFailureText(String? code) => switch (code) {
      'unauthorized' => '模型服务拒绝认证，请核对供应商凭据',
      'forbidden' => '当前账号没有所需权限',
      'quota_exhausted' => '模型调用额度已用完',
      'rate_limited' => '模型服务限流，请稍后再试',
      'provider_timeout' => '模型响应超时',
      'provider_unavailable' => '模型服务不可用',
      'provider_error' => '模型调用失败',
      'invalid_model_output' => '模型输出未通过格式校验',
      'unsupported_capability' => '当前模型不支持所需能力',
      'secret_missing' => '模型服务尚未配置凭据',
      'config_invalid' => '模型配置未通过校验',
      'internal' => '生成未完成，具体原因未确认',
      _ => null,
    };

class ChatMessage {
  const ChatMessage({
    required this.messageId,
    required this.turnId,
    this.clientTurnId,
    required this.role,
    required this.text,
    required this.state,
    required this.sequence,
    required this.createdAt,
    this.modelLabel,
    this.errorCode,
    this.attempt,
    this.recalled = false,
    this.handledAs,
    this.handledReason,
    this.receiver,
    this.senderName,
    this.deliveryConfirmed = false,
    this.recordOnly = false,
    this.historyOnly = false,
  });

  final String messageId;
  final String? clientTurnId;
  final String? turnId;
  final String role;
  final String text;
  final String state;
  final int sequence;
  final DateTime createdAt;
  final String? modelLabel;
  final String? errorCode;
  final int? attempt;
  final bool recalled;
  final String? handledAs;
  final String? handledReason;
  final String? receiver;
  final String? senderName;
  final bool deliveryConfirmed;
  final bool recordOnly;
  final bool historyOnly;

  bool get isActor => role == 'actor';
  bool get isFailed => state == 'failed';
  String? get failureReason => isFailed
      ? turnFailureText(errorCode)
      : handledAs == 'failed'
          ? handledReason
          : null;
  bool get isStopped => state == 'stopped';

  ChatMessage withState(String next, {String? turnId, bool hide = false}) =>
      ChatMessage(
          messageId: messageId,
          clientTurnId: clientTurnId,
          turnId: turnId ?? this.turnId,
          role: role,
          text: hide ? '' : text,
          state: next,
          sequence: sequence,
          createdAt: createdAt,
          attempt: attempt,
          modelLabel: modelLabel,
          errorCode: errorCode,
          handledAs: handledAs,
          handledReason: handledReason,
          receiver: receiver,
          senderName: senderName,
          deliveryConfirmed: deliveryConfirmed,
          recordOnly: recordOnly,
          historyOnly: historyOnly,
          recalled: recalled || hide);

  ChatMessage asRecalled() => withState(state, hide: true);

  static ChatMessage? fromEvent(Object? raw) {
    if (raw is! Map<String, dynamic> ||
        (raw['attempt'] != null && _attempt(raw['attempt']) == null)) {
      return null;
    }
    try {
      return ChatMessage.fromJson(raw);
    } on TypeError {
      // Incomplete nested JSON must not escape a stream listener.
      return null;
    }
  }

  factory ChatMessage.fromJson(Map<String, dynamic> json) => ChatMessage(
        messageId: json['message_id'] as String,
        clientTurnId: json['client_turn_id'] as String?,
        turnId: json['turn_id'] as String?,
        role: json['role'] as String,
        text: json['text'] as String? ?? '',
        state: json['state'] as String? ?? 'unknown',
        attempt: _attempt(json['attempt']),
        recalled: json['recalled_at'] != null || json['retracted_at'] != null,
        handledAs: json['handled_as'] as String?,
        handledReason: json['handled_reason'] as String?,
        receiver: json['receiver'] as String?,
        senderName: json['sender_name'] as String?,
        deliveryConfirmed:
            DateTime.tryParse(json['delivery_confirmed_at'] as String? ?? '') !=
                null,
        recordOnly: json['record_only'] == true,
        historyOnly: json['history_only'] == true,
        sequence: json['sequence'] as int? ?? 0,
        createdAt: DateTime.tryParse(json['created_at'] as String? ?? '') ??
            DateTime.now(),
        modelLabel: json['model_label'] as String?,
        errorCode: json['error_code'] as String?,
      );
}

class TurnView {
  const TurnView({
    required this.turnId,
    required this.state,
    required this.attempt,
    required this.retriable,
    this.errorCode,
    this.modelLabel,
  });

  final String turnId;
  final String state;
  final int? attempt;
  final bool retriable;
  final String? errorCode;
  final String? modelLabel;

  factory TurnView.fromJson(Map<String, dynamic> json) => TurnView(
        turnId: json['turn_id'] as String,
        state: json['state'] as String,
        attempt: _attempt(json['attempt']),
        retriable: json['retriable'] as bool? ?? false,
        errorCode: json['error_code'] as String?,
        modelLabel: json['model_label'] as String?,
      );
}

class MessagePage {
  const MessagePage({required this.messages, this.activeTurn, this.nextBefore});

  final List<ChatMessage> messages;
  final TurnView? activeTurn;
  final String? nextBefore;

  factory MessagePage.fromJson(Map<String, dynamic> json) => MessagePage(
        nextBefore: json['next_before'] as String?,
        messages: (json['messages'] as List<dynamic>)
            .map((e) => ChatMessage.fromJson(e as Map<String, dynamic>))
            .toList(),
        activeTurn: json['active_turn'] == null
            ? null
            : TurnView.fromJson(json['active_turn'] as Map<String, dynamic>),
      );
}

class StopReceipt {
  const StopReceipt(
      {required this.turnId,
      required this.state,
      this.attempt,
      this.wasRunning,
      this.retriable});

  final String turnId;
  final String state;
  final int? attempt;
  final bool? wasRunning;
  final bool? retriable;

  factory StopReceipt.fromJson(Map<String, dynamic> json) {
    final id = json['turn_id'];
    if (id is! String ||
        id.isEmpty ||
        !_hasValidAttempt(json) ||
        (json.containsKey('superseded') && json['superseded'] != false) ||
        (json.containsKey('was_running') && json['was_running'] is! bool) ||
        (json.containsKey('retriable') && json['retriable'] is! bool) ||
        (json.containsKey('state') && json['state'] is! String)) {
      throw const FormatException('停止回执无效');
    }
    return StopReceipt(
      turnId: id,
      state: json['state'] as String? ?? 'unknown',
      attempt: _attempt(json['attempt']),
      wasRunning: json['was_running'] as bool?,
      retriable: json['retriable'] as bool?,
    );
  }
}

class ResumeHeader {
  const ResumeHeader(this.state, this.from, this.complete, this.retriable);

  final String? state;
  final int? from;
  final bool? complete;
  final bool? retriable;

  bool get rebuild => complete == true && from == 0;
}

class ChatEvent {
  const ChatEvent({required this.name, required this.data});

  final String name;
  final Map<String, dynamic> data;

  /// Validate before dispatch. A missing legacy field is distinct from a
  /// malformed value, especially when matching a retry or replacing a draft.
  static ChatEvent? fromWire(String name, Object? data) {
    if (data is! Map<String, dynamic> || !_hasValidAttempt(data)) return null;
    final id = data['turn_id'];
    if ((data.containsKey('turn_id') && (id is! String || id.isEmpty)) ||
        (data.containsKey('retriable') && data['retriable'] is! bool) ||
        (data.containsKey('superseded') && data['superseded'] is! bool) ||
        (data['state'] != null && data['state'] is! String) ||
        (data['text'] != null && data['text'] is! String)) {
      return null;
    }
    final error = data['error'];
    if (error is Map<String, dynamic> &&
        ((error['message'] != null && error['message'] is! String) ||
            (error['retriable'] != null && error['retriable'] is! bool))) {
      return null;
    }
    final frame = ChatEvent(name: name, data: data);
    switch (name) {
      case 'turn.resumed':
        final cursor = data['from'];
        if ((data.containsKey('from') && (cursor is! int || cursor < 0)) ||
            (data.containsKey('complete') && data['complete'] is! bool)) {
          return null;
        }
      case 'turn.snapshot':
        if (data['text'] is! String) return null;
      case 'delta':
        final sequence = data['sequence'];
        if (data['text'] is! String ||
            (data.containsKey('sequence') &&
                (sequence is! int || sequence <= 0))) {
          return null;
        }
      case 'turn.deferred':
        if (id == null ||
            (data.containsKey('clamped') && data['clamped'] is! bool) ||
            (data.containsKey('requested_seconds') &&
                data['requested_seconds'] is! int) ||
            (data.containsKey('applied_seconds') &&
                data['applied_seconds'] is! int)) {
          return null;
        }
      case 'turn.finished':
        if (id == null ||
            !frame.isTerminal ||
            (data['decision'] != null && data['decision'] is! String)) {
          return null;
        }
    }
    return frame;
  }

  String? get turnId => data['turn_id'] as String?;
  String? get state => data['state'] as String?;
  ResumeHeader get resumeHeader => ResumeHeader(
      state, data['from'] as int?, data['complete'] as bool?, retriable);
  int? get sequence => data['sequence'] as int?;
  String? get snapshot => data['text'] as String?;
  String get delta => data['text'] as String? ?? '';
  ChatMessage? get message => ChatMessage.fromEvent(data['message']);
  String? get errorMessage {
    final error = data['error'];
    if (error is Map<String, dynamic>) return error['message'] as String?;
    return null;
  }

  int? get attempt => _attempt(data['attempt']);
  bool get superseded => data['superseded'] == true;
  bool? get retriable {
    final error = data['error'];
    return data['retriable'] as bool? ??
        (error is Map<String, dynamic> ? error['retriable'] as bool? : null);
  }

  String? get terminalState {
    if (superseded) return null;
    // 旧版重放的 turn.failed 也可能带 streaming / stopped。
    final fallback = switch (name) {
      'turn.completed' => 'completed',
      'turn.stopped' => 'stopped',
      'turn.failed' => 'failed',
      'turn.finished' => null,
      _ => null,
    };
    if (fallback == null && name != 'turn.finished') return null;
    final state = data['state'] as String? ?? fallback;
    return isTerminalState(state) ? state : null;
  }

  bool get isFailure => terminalState == 'failed';
  bool get isTerminal => terminalState != null;
}
