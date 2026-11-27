import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../core/theme/tokens.dart';
import '../../models/llm_config.dart';
import '../../providers/llm_config_provider.dart';
import '../../services/llm_config_service.dart';
import '../../ui/ui.dart';

/// Settings > AI provider: pick a provider, enter its key and model, test, save.
///
/// Security notes (docs/SECURITY.md, LLM API key storage):
/// - The key lives only in a text controller until Save/Test; it is cleared after Save.
///   The backend never sends it back, so the UI can only ever show "Saved (…1234)".
/// - Nothing here logs or toasts a key; error text comes from the backend, which scrubs it.
class AiProviderCard extends ConsumerStatefulWidget {
  const AiProviderCard({super.key});

  @override
  ConsumerState<AiProviderCard> createState() => _AiProviderCardState();
}

class _AiProviderCardState extends ConsumerState<AiProviderCard> {
  final _keyCtl = TextEditingController();
  final _urlCtl = TextEditingController();
  final _modelCtl = TextEditingController();

  LlmConfig? _config;
  bool _loading = true;
  String? _loadError;

  String _provider = 'mock';
  bool _showKey = false;
  bool _clearKey = false;
  bool _optIn = false;
  List<String> _fallback = [];
  List<String> _models = [];
  String _modelsSource = '';
  String? _modelsError;

  bool _fetching = false;
  bool _testing = false;
  bool _saving = false;
  LlmTestResult? _testResult;
  String? _saveError;
  String? _saveNote;

  bool get _busy => _fetching || _testing || _saving;

  LlmProviderSpec? get _spec => _config?.spec(_provider);

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _keyCtl.dispose();
    _urlCtl.dispose();
    _modelCtl.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _loadError = null;
    });
    try {
      final cfg = await ref.read(llmConfigServiceProvider).fetch();
      if (!mounted) return;
      setState(() {
        _config = cfg;
        _provider = cfg.spec(cfg.provider) != null ? cfg.provider : 'mock';
        _optIn = cfg.remoteOptIn;
        _fallback = List<String>.of(cfg.fallbackChain);
        _loading = false;
        _syncFields();
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        _loadError = e is LlmConfigException ? e.message : 'Could not load AI provider settings.';
      });
    }
  }

  /// Reset the text fields from the saved view of the selected provider.
  void _syncFields() {
    final spec = _spec;
    final view = _config?.view(_provider) ?? const LlmProviderView();
    _keyCtl.clear();
    _showKey = false;
    _clearKey = false;
    _urlCtl.text = view.baseUrl.isNotEmpty ? view.baseUrl : (spec?.baseUrl ?? '');
    _modelCtl.text = view.model;
    _models = [];
    _modelsSource = '';
    _modelsError = null;
    _testResult = null;
    _saveError = null;
    _saveNote = null;
  }

  void _selectProvider(String? id) {
    if (id == null || id == _provider || _busy) return;
    setState(() {
      _provider = id;
      _syncFields();
    });
  }

  String? _typedKey() {
    final k = _keyCtl.text.trim();
    return k.isEmpty ? null : k;
  }

  String? _validate() {
    final spec = _spec;
    if (spec == null) return 'Choose a provider.';
    if (spec.usesBaseUrl && _urlCtl.text.trim().isEmpty && (spec.isCustom || spec.isOllama || spec.baseUrl.isEmpty)) {
      return 'Base URL is required for ${spec.label}.';
    }
    if (!spec.isMock && _modelCtl.text.trim().isEmpty && !spec.isOllama) {
      return 'Choose or type a model id.';
    }
    final view = _config?.view(_provider) ?? const LlmProviderView();
    if (spec.usesKey && spec.keyRequired && _typedKey() == null && (!view.keySet || _clearKey)) {
      return 'An API key is required for ${spec.label}.';
    }
    return null;
  }

  Future<void> _fetchModels() async {
    final spec = _spec;
    if (spec == null || _busy) return;
    setState(() {
      _fetching = true;
      _modelsError = null;
    });
    try {
      final r = await ref.read(llmConfigServiceProvider).fetchModels(
            provider: _provider,
            baseUrl: spec.usesBaseUrl ? _urlCtl.text.trim() : null,
            apiKey: _typedKey(),
          );
      if (!mounted) return;
      setState(() {
        _fetching = false;
        if (r.ok) {
          _models = r.models;
          _modelsSource = r.source;
          if (r.models.isEmpty) _modelsError = 'The provider returned no models. Type a model id instead.';
        } else {
          _models = [];
          _modelsError = r.message.isNotEmpty ? r.message : 'Could not fetch models.';
        }
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _fetching = false;
        _modelsError = e is LlmConfigException ? e.message : 'Could not fetch models.';
      });
    }
  }

  Future<void> _testConnection() async {
    final spec = _spec;
    if (spec == null || _busy) return;
    setState(() {
      _testing = true;
      _testResult = null;
    });
    try {
      final r = await ref.read(llmConfigServiceProvider).testConnection(
            provider: _provider,
            model: _modelCtl.text.trim(),
            baseUrl: spec.usesBaseUrl ? _urlCtl.text.trim() : null,
            apiKey: _typedKey(),
          );
      if (!mounted) return;
      setState(() {
        _testing = false;
        _testResult = r;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _testing = false;
        _testResult = LlmTestResult(
          ok: false,
          errorClass: 'other',
          message: e is LlmConfigException ? e.message : 'The test could not be run.',
        );
      });
    }
  }

  Future<void> _save() async {
    final spec = _spec;
    if (spec == null || _busy) return;
    final problem = _validate();
    if (problem != null) {
      setState(() {
        _saveError = problem;
        _saveNote = null;
      });
      return;
    }
    setState(() {
      _saving = true;
      _saveError = null;
      _saveNote = null;
    });
    try {
      final cfg = await ref.read(llmConfigServiceProvider).save(
            provider: _provider,
            model: spec.isMock ? null : _modelCtl.text.trim(),
            baseUrl: spec.usesBaseUrl ? _urlCtl.text.trim() : null,
            apiKey: _typedKey(),
            clearKey: _clearKey,
            fallbackChain: _fallback,
            remoteOptIn: _optIn,
          );
      if (!mounted) return;
      setState(() {
        _saving = false;
        _config = cfg;
        _optIn = cfg.remoteOptIn;
        _fallback = List<String>.of(cfg.fallbackChain);
        final keep = _models;
        final keepSource = _modelsSource;
        _syncFields(); // clears the typed key: it is never shown again
        _models = keep;
        _modelsSource = keepSource;
        _saveNote = cfg.warnings.isEmpty ? 'Saved.' : 'Saved. ${cfg.warnings.join(' ')}';
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _saving = false;
        _saveError = e is LlmConfigException ? e.message : 'Could not save the AI provider settings.';
      });
    }
  }

  Future<void> _toggleOptIn(bool? value) async {
    if (value == null || _busy) return;
    if (!value) {
      setState(() => _optIn = false);
      return;
    }
    final label = _spec?.label ?? 'this provider';
    final ok = await showDialog<bool>(
      context: context,
      builder: (_) => RemoteOptInDialog(providerLabel: label),
    );
    if (!mounted) return;
    if (ok == true) setState(() => _optIn = true);
  }

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    final cfg = _config;

    Widget body;
    if (_loading) {
      body = const Padding(
        padding: ClairInsets.allLg,
        child: Center(child: CircularProgressIndicator()),
      );
    } else if (cfg == null) {
      body = Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          _Notice(
            icon: Icons.cloud_off_outlined,
            color: tokens.danger,
            text: _loadError ?? 'AI provider settings are unavailable.',
          ),
          const SizedBox(height: ClairSpacing.md),
          CsButton(label: 'Retry', variant: CsButtonVariant.secondary, onPressed: _load),
        ],
      );
    } else {
      body = _buildForm(context, cfg);
    }

    return CsCard(
      title: 'AI provider',
      subtitle: 'Choose which model powers the Builder, Evaluator, Fixer and Assistant agents.',
      trailing: cfg == null ? null : _ActiveSummary(config: cfg),
      child: body,
    );
  }

  Widget _buildForm(BuildContext context, LlmConfig cfg) {
    final tokens = context.tokens;
    final spec = _spec!;
    final view = cfg.view(_provider);
    final theme = Theme.of(context).textTheme;
    final sectionGap = const SizedBox(height: ClairSpacing.lg);

    final keyHelper = !spec.usesKey
        ? null
        : view.keySet && !_clearKey
            ? (view.keySource == 'env'
                ? 'Provided by an environment variable (${view.keyHint}). It takes precedence over a saved key.'
                : 'Saved (${view.keyHint}). Leave blank to keep it.')
            : (spec.keyRequired ? 'Required.' : 'Optional for this provider.');

    final others = cfg.catalog.where((s) => s.id != _provider).toList();
    final addable = others.where((s) => !_fallback.contains(s.id) && s.id != 'mock').toList();

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        if (spec.remote) ...[
          _Notice(
            icon: Icons.warning_amber_rounded,
            color: tokens.warning,
            text: 'Your project code and findings are sent to this provider. '
                'Secrets are redacted first, but treat the provider as a third party.',
          ),
          sectionGap,
        ],
        DropdownButtonFormField<String>(
          key: const ValueKey('ai-provider-dropdown'),
          initialValue: _provider,
          isExpanded: true,
          decoration: const InputDecoration(labelText: 'Provider'),
          items: [
            for (final s in cfg.catalog) DropdownMenuItem(value: s.id, child: Text(s.label)),
          ],
          onChanged: _busy ? null : _selectProvider,
        ),
        if (spec.docsHint.isNotEmpty) ...[
          const SizedBox(height: ClairSpacing.xs),
          Text(spec.docsHint, style: theme.bodySmall?.copyWith(color: tokens.textSecondary)),
        ],
        if (spec.usesKey) ...[
          sectionGap,
          TextField(
            key: const ValueKey('ai-key-field'),
            controller: _keyCtl,
            obscureText: !_showKey,
            enabled: !_busy,
            autocorrect: false,
            enableSuggestions: false,
            decoration: InputDecoration(
              labelText: spec.keyRequired ? 'API key' : 'API key (optional)',
              helperText: keyHelper,
              helperMaxLines: 2,
              suffixIcon: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  IconButton(
                    key: const ValueKey('ai-key-eye'),
                    tooltip: _showKey ? 'Hide key' : 'Show key',
                    icon: Icon(_showKey ? Icons.visibility_off_outlined : Icons.visibility_outlined),
                    onPressed: () => setState(() => _showKey = !_showKey),
                  ),
                  if (view.keySet && view.keySource == 'saved')
                    IconButton(
                      key: const ValueKey('ai-key-clear'),
                      tooltip: _clearKey ? 'Keep the saved key' : 'Clear the saved key on Save',
                      icon: Icon(_clearKey ? Icons.undo : Icons.delete_outline),
                      onPressed: _busy ? null : () => setState(() => _clearKey = !_clearKey),
                    ),
                ],
              ),
            ),
          ),
          if (_clearKey)
            Padding(
              padding: ClairInsets.yXs,
              child: Text(
                'The saved key will be removed when you press Save.',
                style: theme.bodySmall?.copyWith(color: tokens.warning),
              ),
            ),
        ],
        if (spec.usesBaseUrl) ...[
          sectionGap,
          TextField(
            key: const ValueKey('ai-url-field'),
            controller: _urlCtl,
            enabled: !_busy,
            keyboardType: TextInputType.url,
            autocorrect: false,
            decoration: InputDecoration(
              labelText: (spec.isCustom || spec.isOllama) ? 'Base URL (required)' : 'Base URL',
              hintText: spec.isCustom ? 'https://my-server.example/v1' : null,
              helperText: spec.isCustom
                  ? 'The server must expose /chat/completions (OpenAI-compatible).'
                  : 'Prefilled from the preset; change it only for a proxy.',
              helperMaxLines: 2,
            ),
          ),
        ],
        if (!spec.isMock) ...[
          sectionGap,
          if (_models.isNotEmpty) ...[
            DropdownButtonFormField<String>(
              key: ValueKey('ai-models-dropdown-${_models.length}'),
              initialValue: _models.contains(_modelCtl.text.trim()) ? _modelCtl.text.trim() : null,
              isExpanded: true,
              decoration: InputDecoration(
                labelText: _modelsSource == 'static' ? 'Suggested models' : 'Available models (${_models.length})',
              ),
              items: [for (final m in _models) DropdownMenuItem(value: m, child: Text(m, overflow: TextOverflow.ellipsis))],
              onChanged: _busy
                  ? null
                  : (m) {
                      if (m != null) setState(() => _modelCtl.text = m);
                    },
            ),
            const SizedBox(height: ClairSpacing.md),
          ],
          TextField(
            key: const ValueKey('ai-model-field'),
            controller: _modelCtl,
            enabled: !_busy,
            autocorrect: false,
            decoration: InputDecoration(
              labelText: 'Model id',
              helperText: 'Type any model id, or press Fetch models to pick one.',
              helperMaxLines: 2,
              errorText: _modelsError,
            ),
          ),
          if (_models.isEmpty && spec.suggestedModels.isNotEmpty) ...[
            const SizedBox(height: ClairSpacing.sm),
            Wrap(
              spacing: ClairSpacing.sm,
              runSpacing: ClairSpacing.xs,
              children: [
                for (final m in spec.suggestedModels)
                  ActionChip(
                    label: Text(m),
                    onPressed: _busy ? null : () => setState(() => _modelCtl.text = m),
                  ),
              ],
            ),
          ],
        ],
        sectionGap,
        _FallbackEditor(
          chain: _fallback,
          labels: {for (final s in cfg.catalog) s.id: s.label},
          addable: addable,
          enabled: !_busy,
          onRemove: (id) => setState(() => _fallback = _fallback.where((e) => e != id).toList()),
          onAdd: (id) => setState(() => _fallback = [..._fallback, id]),
        ),
        if (spec.remote) ...[
          sectionGap,
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Checkbox(
                key: const ValueKey('ai-optin-checkbox'),
                value: _optIn,
                onChanged: _busy ? null : _toggleOptIn,
              ),
              const SizedBox(width: ClairSpacing.sm),
              Expanded(
                child: Padding(
                  padding: ClairInsets.y6,
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text('Allow sending project code and findings to remote providers', style: theme.titleMedium),
                      const SizedBox(height: ClairSpacing.xxs),
                      Text(
                        'Required for ${spec.label} and any other cloud provider. Without it scans '
                        'fall back to a local or offline model.',
                        style: theme.bodySmall?.copyWith(color: tokens.textSecondary),
                      ),
                    ],
                  ),
                ),
              ),
            ],
          ),
        ],
        sectionGap,
        Wrap(
          spacing: ClairSpacing.sm,
          runSpacing: ClairSpacing.sm,
          children: [
            if (!spec.isMock)
              CsButton(
                label: 'Fetch models',
                icon: const Icon(Icons.list_alt_outlined, size: 16),
                variant: CsButtonVariant.secondary,
                isLoading: _fetching,
                onPressed: _busy ? null : _fetchModels,
              ),
            CsButton(
              label: 'Test connection',
              icon: const Icon(Icons.bolt_outlined, size: 16),
              variant: CsButtonVariant.secondary,
              isLoading: _testing,
              onPressed: _busy ? null : _testConnection,
            ),
            CsButton(
              label: 'Save',
              icon: const Icon(Icons.save_outlined, size: 16),
              isLoading: _saving,
              onPressed: _busy ? null : _save,
            ),
          ],
        ),
        if (_testResult != null) ...[
          const SizedBox(height: ClairSpacing.md),
          _TestResultView(result: _testResult!),
        ],
        if (_saveError != null) ...[
          const SizedBox(height: ClairSpacing.md),
          _Notice(icon: Icons.error_outline, color: tokens.danger, text: _saveError!),
        ],
        if (_saveNote != null) ...[
          const SizedBox(height: ClairSpacing.md),
          _Notice(icon: Icons.check_circle_outline, color: tokens.success, text: _saveNote!),
        ],
      ],
    );
  }
}

/// "Active: OpenAI · model" plus the shared mode badge. Offline/mock is never shown as live.
class _ActiveSummary extends StatelessWidget {
  const _ActiveSummary({required this.config});

  final LlmConfig config;

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    final spec = config.activeSpec;
    final view = config.view(config.provider);
    final modeId = effectiveModeId(config);
    final model = (spec?.isMock ?? true) || view.model.isEmpty ? '' : ' · ${view.model}';
    return Column(
      key: const ValueKey('ai-active-summary'),
      crossAxisAlignment: CrossAxisAlignment.end,
      children: [
        ModeBadge(modeId: modeId, label: effectiveModeLabel(modeId), isSmall: true),
        const SizedBox(height: ClairSpacing.xs),
        Text(
          'Active: ${spec?.label ?? config.provider}$model',
          style: Theme.of(context).textTheme.bodySmall?.copyWith(color: tokens.textSecondary),
        ),
      ],
    );
  }
}

class _Notice extends StatelessWidget {
  const _Notice({required this.icon, required this.color, required this.text});

  final IconData icon;
  final Color color;
  final String text;

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    return Container(
      width: double.infinity,
      padding: ClairInsets.allMd,
      decoration: BoxDecoration(
        color: color.withValues(alpha: tokens.isDark ? 0.12 : 0.08),
        borderRadius: BorderRadius.circular(ClairRadius.md),
        border: Border.all(color: color.withValues(alpha: 0.35)),
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(icon, size: 18, color: color),
          const SizedBox(width: ClairSpacing.sm),
          Expanded(
            child: Text(text, style: Theme.of(context).textTheme.bodySmall?.copyWith(color: tokens.textPrimary)),
          ),
        ],
      ),
    );
  }
}

class _TestResultView extends StatelessWidget {
  const _TestResultView({required this.result});

  final LlmTestResult result;

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    if (result.ok) {
      return KeyedSubtree(
        key: const ValueKey('ai-test-result-ok'),
        child: _Notice(
          icon: Icons.check_circle_outline,
          color: tokens.success,
          text: result.latencyMs > 0 ? 'Connected in ${result.latencyMs} ms.' : 'Connected.',
        ),
      );
    }
    return KeyedSubtree(
      key: const ValueKey('ai-test-result-fail'),
      child: _Notice(
        icon: Icons.error_outline,
        color: tokens.danger,
        text: result.message.isNotEmpty ? result.message : 'The connection test failed (${result.errorClass ?? 'other'}).',
      ),
    );
  }
}

class _FallbackEditor extends StatelessWidget {
  const _FallbackEditor({
    required this.chain,
    required this.labels,
    required this.addable,
    required this.enabled,
    required this.onRemove,
    required this.onAdd,
  });

  final List<String> chain;
  final Map<String, String> labels;
  final List<LlmProviderSpec> addable;
  final bool enabled;
  final ValueChanged<String> onRemove;
  final ValueChanged<String> onAdd;

  @override
  Widget build(BuildContext context) {
    final tokens = context.tokens;
    final theme = Theme.of(context).textTheme;
    return Column(
      key: const ValueKey('ai-fallback-editor'),
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('Fallback order (optional)', style: theme.titleMedium?.copyWith(color: tokens.textPrimary)),
        const SizedBox(height: ClairSpacing.xs),
        Text(
          'If the chosen provider fails, these are tried in order. The offline demo is always last and, '
          'if it ever answers, the scan is labelled offline AI.',
          style: theme.bodySmall?.copyWith(color: tokens.textSecondary),
        ),
        const SizedBox(height: ClairSpacing.sm),
        Wrap(
          spacing: ClairSpacing.sm,
          runSpacing: ClairSpacing.xs,
          crossAxisAlignment: WrapCrossAlignment.center,
          children: [
            for (var i = 0; i < chain.length; i++)
              InputChip(
                key: ValueKey('ai-fallback-chip-${chain[i]}'),
                label: Text('${i + 1}. ${labels[chain[i]] ?? chain[i]}'),
                onDeleted: enabled ? () => onRemove(chain[i]) : null,
              ),
            if (addable.isNotEmpty)
              PopupMenuButton<String>(
                key: const ValueKey('ai-fallback-add'),
                enabled: enabled,
                tooltip: 'Add a fallback provider',
                onSelected: onAdd,
                itemBuilder: (_) => [for (final s in addable) PopupMenuItem(value: s.id, child: Text(s.label))],
                child: const Chip(avatar: Icon(Icons.add, size: 16), label: Text('Add fallback')),
              ),
          ],
        ),
      ],
    );
  }
}

/// In-app confirmation before enabling remote providers (nothing is sent until the user agrees).
class RemoteOptInDialog extends StatelessWidget {
  const RemoteOptInDialog({super.key, required this.providerLabel});

  final String providerLabel;

  @override
  Widget build(BuildContext context) {
    return AlertDialog(
      title: const Text('Send project data to a remote provider?'),
      content: Text(
        'With this enabled, excerpts of your project code, HTTP evidence and findings are sent to '
        '$providerLabel and any other remote provider you configure. Obvious secrets are redacted '
        'first, but the provider still sees the rest. Do not enable this for code you may not share.',
      ),
      actions: [
        TextButton(onPressed: () => Navigator.of(context).pop(false), child: const Text('Cancel')),
        FilledButton(onPressed: () => Navigator.of(context).pop(true), child: const Text('I understand, allow')),
      ],
    );
  }
}
