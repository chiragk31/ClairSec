/// AI provider configuration models (Settings > AI provider).
///
/// The backend never returns an API key: only `keySet` and a masked `keyHint`
/// (e.g. "…1234"). Nothing in this file stores or exposes a key.
library;

class LlmProviderSpec {
  const LlmProviderSpec({
    required this.id,
    required this.label,
    required this.kind,
    this.baseUrl = '',
    this.keyRequired = true,
    this.suggestedModels = const [],
    this.docsHint = '',
    this.remote = true,
    this.baseUrlEditable = false,
  });

  final String id;
  final String label;

  /// anthropic | openai_compat | ollama | mock
  final String kind;
  final String baseUrl;
  final bool keyRequired;
  final List<String> suggestedModels;
  final String docsHint;

  /// Remote providers send project code and findings off this machine.
  final bool remote;
  final bool baseUrlEditable;

  bool get isMock => kind == 'mock';
  bool get isOllama => kind == 'ollama';
  bool get isCustom => id == 'custom';

  /// Offline demo has no URL, Anthropic uses its own fixed endpoint.
  bool get usesBaseUrl => kind == 'openai_compat' || kind == 'ollama';

  /// Ollama runs locally and the offline demo needs nothing: neither has a key field.
  bool get usesKey => kind != 'mock' && kind != 'ollama';

  factory LlmProviderSpec.fromJson(Map<String, dynamic> j) => LlmProviderSpec(
        id: j['id'] as String,
        label: (j['label'] as String?) ?? (j['id'] as String),
        kind: (j['kind'] as String?) ?? 'openai_compat',
        baseUrl: (j['base_url'] as String?) ?? '',
        keyRequired: j['key_required'] != false,
        suggestedModels: ((j['suggested_models'] as List?) ?? const []).map((e) => e.toString()).toList(),
        docsHint: (j['docs_hint'] as String?) ?? '',
        remote: j['remote'] != false,
        baseUrlEditable: j['base_url_editable'] == true,
      );
}

class LlmProviderView {
  const LlmProviderView({
    this.baseUrl = '',
    this.model = '',
    this.keySet = false,
    this.keyHint = '',
    this.keySource = 'none',
  });

  final String baseUrl;
  final String model;
  final bool keySet;

  /// Masked last four characters, e.g. "…1234". Never the key.
  final String keyHint;

  /// env | saved | none
  final String keySource;

  factory LlmProviderView.fromJson(Map<String, dynamic> j) => LlmProviderView(
        baseUrl: (j['base_url'] as String?) ?? '',
        model: (j['model'] as String?) ?? '',
        keySet: j['key_set'] == true,
        keyHint: (j['key_hint'] as String?) ?? '',
        keySource: (j['key_source'] as String?) ?? 'none',
      );
}

class LlmConfig {
  const LlmConfig({
    required this.catalog,
    required this.provider,
    required this.providers,
    this.fallbackChain = const [],
    this.remoteOptIn = false,
    this.warnings = const [],
  });

  final List<LlmProviderSpec> catalog;
  final String provider;
  final Map<String, LlmProviderView> providers;
  final List<String> fallbackChain;
  final bool remoteOptIn;
  final List<String> warnings;

  LlmProviderSpec? spec(String id) {
    for (final s in catalog) {
      if (s.id == id) return s;
    }
    return null;
  }

  LlmProviderView view(String id) => providers[id] ?? const LlmProviderView();

  LlmProviderSpec? get activeSpec => spec(provider);

  factory LlmConfig.fromJson(Map<String, dynamic> j) {
    final provs = <String, LlmProviderView>{};
    ((j['providers'] as Map?) ?? const {}).forEach((k, v) {
      provs[k.toString()] = LlmProviderView.fromJson((v as Map).cast<String, dynamic>());
    });
    return LlmConfig(
      catalog: ((j['catalog'] as List?) ?? const [])
          .map((e) => LlmProviderSpec.fromJson((e as Map).cast<String, dynamic>()))
          .toList(),
      provider: (j['provider'] as String?) ?? 'mock',
      providers: provs,
      fallbackChain: ((j['fallback_chain'] as List?) ?? const []).map((e) => e.toString()).toList(),
      remoteOptIn: j['remote_opt_in'] == true,
      warnings: ((j['warnings'] as List?) ?? const []).map((e) => e.toString()).toList(),
    );
  }
}

/// Experience-mode id for the saved selection, using the same ids as the backend and
/// [ModeBadge]: offline/mock is never presented as live, and a remote provider that is
/// not opted in (or has no key) is not live either because scans fall back.
String effectiveModeId(LlmConfig config) {
  final spec = config.activeSpec;
  if (spec == null || spec.isMock) return 'live_offline_ai';
  if (spec.isOllama) return 'live_local_ai';
  final view = config.view(spec.id);
  final ready = (!spec.keyRequired || view.keySet) && view.model.isNotEmpty;
  return (config.remoteOptIn && ready) ? 'live' : 'live_offline_ai';
}

String effectiveModeLabel(String modeId) => switch (modeId) {
      'live' => 'LIVE',
      'live_local_ai' => 'LIVE · LOCAL AI',
      _ => 'LIVE · OFFLINE AI',
    };

class LlmModelsResult {
  const LlmModelsResult({required this.ok, this.models = const [], this.source = '', this.errorClass, this.message = ''});

  final bool ok;
  final List<String> models;

  /// live | static
  final String source;
  final String? errorClass;
  final String message;

  factory LlmModelsResult.fromJson(Map<String, dynamic> j) => LlmModelsResult(
        ok: j['ok'] == true,
        models: ((j['models'] as List?) ?? const []).map((e) => e.toString()).toList(),
        source: (j['source'] as String?) ?? '',
        errorClass: j['error_class'] as String?,
        message: (j['message'] as String?) ?? '',
      );
}

class LlmTestResult {
  const LlmTestResult({
    required this.ok,
    this.latencyMs = 0,
    this.provider = '',
    this.model = '',
    this.errorClass,
    this.message = '',
  });

  final bool ok;
  final int latencyMs;
  final String provider;
  final String model;

  /// bad_key | wrong_url | model_not_found | rate_limited | network | timeout | other
  final String? errorClass;
  final String message;

  factory LlmTestResult.fromJson(Map<String, dynamic> j) => LlmTestResult(
        ok: j['ok'] == true,
        latencyMs: (j['latency_ms'] as num?)?.toInt() ?? 0,
        provider: (j['provider'] as String?) ?? '',
        model: (j['model'] as String?) ?? '',
        errorClass: j['error_class'] as String?,
        message: (j['message'] as String?) ?? '',
      );
}
