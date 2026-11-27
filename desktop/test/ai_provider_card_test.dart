import 'dart:async';

import 'package:desktop/core/theme/app_theme.dart';
import 'package:desktop/features/settings/ai_provider_card.dart';
import 'package:desktop/models/llm_config.dart';
import 'package:desktop/providers/llm_config_provider.dart';
import 'package:desktop/services/llm_config_service.dart';
import 'package:desktop/ui/ui.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

const _canary = 'sk-canary-LLMKEY-0123456789abcdef-9876';

const _catalog = <LlmProviderSpec>[
  LlmProviderSpec(
    id: 'anthropic',
    label: 'Anthropic',
    kind: 'anthropic',
    baseUrl: 'https://api.anthropic.com',
    suggestedModels: ['claude-opus-5'],
  ),
  LlmProviderSpec(id: 'openai', label: 'OpenAI', kind: 'openai_compat', baseUrl: 'https://api.openai.com/v1'),
  LlmProviderSpec(
    id: 'ollama',
    label: 'Ollama (local)',
    kind: 'ollama',
    baseUrl: 'http://127.0.0.1:11434',
    keyRequired: false,
    remote: false,
    baseUrlEditable: true,
    suggestedModels: ['llama3.2'],
  ),
  LlmProviderSpec(
    id: 'custom',
    label: 'Custom OpenAI-compatible',
    kind: 'openai_compat',
    keyRequired: false,
    baseUrlEditable: true,
  ),
  LlmProviderSpec(id: 'mock', label: 'Offline demo', kind: 'mock', keyRequired: false, remote: false),
];

LlmConfig _config({
  String provider = 'mock',
  Map<String, LlmProviderView> views = const {},
  bool optIn = false,
  List<String> chain = const ['ollama', 'mock'],
  List<String> warnings = const [],
}) =>
    LlmConfig(
      catalog: _catalog,
      provider: provider,
      providers: views,
      remoteOptIn: optIn,
      fallbackChain: chain,
      warnings: warnings,
    );

class _SaveCall {
  _SaveCall(this.provider, this.model, this.baseUrl, this.apiKey, this.clearKey, this.optIn);
  final String provider;
  final String? model;
  final String? baseUrl;
  final String? apiKey;
  final bool clearKey;
  final bool? optIn;
}

class FakeLlmService extends LlmConfigService {
  FakeLlmService(this.config);

  LlmConfig config;
  LlmTestResult testResult = const LlmTestResult(ok: true, latencyMs: 123, provider: 'openai', model: 'm');
  LlmModelsResult modelsResult = const LlmModelsResult(ok: true, models: ['model-a', 'model-b'], source: 'live');
  LlmConfigException? saveError;
  Completer<LlmTestResult>? testGate;
  final saves = <_SaveCall>[];
  final tests = <Map<String, String?>>[];

  @override
  Future<LlmConfig> fetch() async => config;

  @override
  Future<LlmConfig> save({
    required String provider,
    String? model,
    String? baseUrl,
    String? apiKey,
    bool clearKey = false,
    List<String>? fallbackChain,
    bool? remoteOptIn,
  }) async {
    saves.add(_SaveCall(provider, model, baseUrl, apiKey, clearKey, remoteOptIn));
    if (saveError != null) throw saveError!;
    final hasKey = (apiKey != null && apiKey.isNotEmpty) || (config.view(provider).keySet && !clearKey);
    config = LlmConfig(
      catalog: _catalog,
      provider: provider,
      providers: {
        ...config.providers,
        provider: LlmProviderView(
          baseUrl: baseUrl ?? '',
          model: model ?? '',
          keySet: hasKey,
          keyHint: hasKey ? '…9876' : '',
          keySource: hasKey ? 'saved' : 'none',
        ),
      },
      remoteOptIn: remoteOptIn ?? config.remoteOptIn,
      fallbackChain: fallbackChain ?? config.fallbackChain,
    );
    return config;
  }

  @override
  Future<LlmModelsResult> fetchModels({required String provider, String? baseUrl, String? apiKey}) async =>
      modelsResult;

  @override
  Future<LlmTestResult> testConnection({
    required String provider,
    String? model,
    String? baseUrl,
    String? apiKey,
  }) async {
    tests.add({'provider': provider, 'model': model, 'baseUrl': baseUrl, 'apiKey': apiKey});
    if (testGate != null) return testGate!.future;
    return testResult;
  }
}

Future<void> _pump(WidgetTester tester, FakeLlmService service) async {
  tester.view.physicalSize = const Size(1000, 2000);
  tester.view.devicePixelRatio = 1.0;
  addTearDown(tester.view.resetPhysicalSize);
  await tester.pumpWidget(
    ProviderScope(
      overrides: [llmConfigServiceProvider.overrideWithValue(service)],
      child: MaterialApp(
        theme: AppTheme.dark,
        home: const Scaffold(body: SingleChildScrollView(child: AiProviderCard())),
      ),
    ),
  );
  await tester.pumpAndSettle();
}

Future<void> _choose(WidgetTester tester, String label) async {
  await tester.tap(find.byKey(const ValueKey('ai-provider-dropdown')));
  await tester.pumpAndSettle();
  await tester.tap(find.text(label).last);
  await tester.pumpAndSettle();
}

Finder get _keyField => find.byKey(const ValueKey('ai-key-field'));
Finder get _urlField => find.byKey(const ValueKey('ai-url-field'));
Finder get _modelField => find.byKey(const ValueKey('ai-model-field'));

VoidCallback? _onPressed(WidgetTester tester, String label) =>
    tester.widget<CsButton>(find.widgetWithText(CsButton, label)).onPressed;

void main() {
  group('provider type selection', () {
    testWidgets('Custom shows a required base URL and an optional key', (tester) async {
      await _pump(tester, FakeLlmService(_config()));
      await _choose(tester, 'Custom OpenAI-compatible');
      expect(_urlField, findsOneWidget);
      expect(find.text('Base URL (required)'), findsOneWidget);
      expect(_keyField, findsOneWidget);
      expect(find.text('API key (optional)'), findsOneWidget);
      expect(_modelField, findsOneWidget);
      expect(find.textContaining('sent to this provider'), findsOneWidget);
    });

    testWidgets('Ollama shows a base URL and no key field, and no remote warning', (tester) async {
      await _pump(tester, FakeLlmService(_config()));
      await _choose(tester, 'Ollama (local)');
      expect(_urlField, findsOneWidget);
      expect(tester.widget<TextField>(_urlField).controller!.text, 'http://127.0.0.1:11434');
      expect(_keyField, findsNothing);
      expect(find.textContaining('sent to this provider'), findsNothing);
      expect(find.byKey(const ValueKey('ai-optin-checkbox')), findsNothing);
    });

    testWidgets('Offline demo shows neither URL nor key nor model', (tester) async {
      await _pump(tester, FakeLlmService(_config(provider: 'openai')));
      await _choose(tester, 'Offline demo');
      expect(_urlField, findsNothing);
      expect(_keyField, findsNothing);
      expect(_modelField, findsNothing);
      expect(find.text('Fetch models'), findsNothing);
    });

    testWidgets('a preset prefills its base URL and shows the remote warning', (tester) async {
      await _pump(tester, FakeLlmService(_config()));
      await _choose(tester, 'OpenAI');
      expect(tester.widget<TextField>(_urlField).controller!.text, 'https://api.openai.com/v1');
      expect(find.text('API key'), findsOneWidget);
      expect(find.textContaining('Your project code and findings are sent to this provider'), findsOneWidget);
      expect(find.byKey(const ValueKey('ai-optin-checkbox')), findsOneWidget);
    });
  });

  group('key handling', () {
    testWidgets('saved key shows a masked hint and is never prefilled', (tester) async {
      final svc = FakeLlmService(_config(
        provider: 'openai',
        views: const {
          'openai': LlmProviderView(
            baseUrl: 'https://api.openai.com/v1',
            model: 'some-model',
            keySet: true,
            keyHint: '…1234',
            keySource: 'saved',
          ),
        },
      ));
      await _pump(tester, svc);
      expect(find.text('Saved (…1234). Leave blank to keep it.'), findsOneWidget);
      expect(tester.widget<TextField>(_keyField).controller!.text, isEmpty);
      expect(find.byKey(const ValueKey('ai-key-clear')), findsOneWidget);
    });

    testWidgets('typed key is obscured, the eye reveals it, and Save never shows it afterwards', (tester) async {
      final svc = FakeLlmService(_config());
      await _pump(tester, svc);
      await _choose(tester, 'OpenAI');
      await tester.enterText(_keyField, _canary);
      await tester.enterText(_modelField, 'some-model');
      expect(tester.widget<TextField>(_keyField).obscureText, isTrue);
      await tester.tap(find.byKey(const ValueKey('ai-key-eye')));
      await tester.pump();
      expect(tester.widget<TextField>(_keyField).obscureText, isFalse);

      await tester.tap(find.text('Save'));
      await tester.pumpAndSettle();

      expect(svc.saves, hasLength(1));
      expect(svc.saves.single.apiKey, _canary);
      expect(svc.saves.single.provider, 'openai');
      expect(svc.saves.single.model, 'some-model');
      // after saving, the key is gone from the field and from the whole widget tree
      expect(tester.widget<TextField>(_keyField).controller!.text, isEmpty);
      expect(find.textContaining(_canary), findsNothing);
      expect(find.text('Saved (…9876). Leave blank to keep it.'), findsOneWidget);
      expect(find.text('Saved.'), findsOneWidget);
      expect(tester.widget<TextField>(_keyField).obscureText, isTrue);
    });

    testWidgets('clear-key action sends clear_key and a missing required key blocks Save', (tester) async {
      final svc = FakeLlmService(_config(
        provider: 'openai',
        views: const {
          'openai': LlmProviderView(
            baseUrl: 'https://api.openai.com/v1',
            model: 'm',
            keySet: true,
            keyHint: '…1234',
            keySource: 'saved',
          ),
        },
      ));
      await _pump(tester, svc);
      await tester.tap(find.byKey(const ValueKey('ai-key-clear')));
      await tester.pump();
      expect(find.textContaining('will be removed'), findsOneWidget);
      await tester.tap(find.text('Save'));
      await tester.pumpAndSettle();
      expect(svc.saves, isEmpty); // required key would be gone: blocked client-side
      expect(find.textContaining('API key is required'), findsOneWidget);

      await _choose(tester, 'Custom OpenAI-compatible');
      await tester.enterText(_urlField, 'https://my.example/v1');
      await tester.enterText(_modelField, 'x');
      await tester.tap(find.text('Save'));
      await tester.pumpAndSettle();
      expect(svc.saves.single.provider, 'custom');
      expect(svc.saves.single.apiKey, isNull);
    });
  });

  group('test connection', () {
    testWidgets('success shows latency', (tester) async {
      final svc = FakeLlmService(_config());
      await _pump(tester, svc);
      await _choose(tester, 'OpenAI');
      await tester.enterText(_keyField, _canary);
      await tester.enterText(_modelField, 'm');
      await tester.tap(find.text('Test connection'));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('ai-test-result-ok')), findsOneWidget);
      expect(find.text('Connected in 123 ms.'), findsOneWidget);
      expect(svc.tests.single['apiKey'], _canary);
      expect(svc.tests.single['model'], 'm');
    });

    testWidgets('failure shows the plain-language error', (tester) async {
      final svc = FakeLlmService(_config())
        ..testResult = const LlmTestResult(
          ok: false,
          errorClass: 'bad_key',
          message: 'The provider rejected the API key.',
        );
      await _pump(tester, svc);
      await _choose(tester, 'Custom OpenAI-compatible');
      await tester.enterText(_urlField, 'https://my.example/v1');
      await tester.enterText(_modelField, 'x');
      await tester.tap(find.text('Test connection'));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('ai-test-result-fail')), findsOneWidget);
      expect(find.text('The provider rejected the API key.'), findsOneWidget);
    });

    testWidgets('buttons are disabled while a request is in flight', (tester) async {
      final svc = FakeLlmService(_config())..testGate = Completer<LlmTestResult>();
      await _pump(tester, svc);
      await _choose(tester, 'Custom OpenAI-compatible');
      await tester.enterText(_urlField, 'https://my.example/v1');
      await tester.enterText(_modelField, 'x');
      await tester.tap(find.text('Test connection'));
      await tester.pump();
      expect(_onPressed(tester, 'Save'), isNull);
      expect(_onPressed(tester, 'Fetch models'), isNull);
      expect(_onPressed(tester, 'Test connection'), isNull);
      svc.testGate!.complete(const LlmTestResult(ok: true, latencyMs: 5));
      await tester.pumpAndSettle();
      expect(_onPressed(tester, 'Save'), isNotNull);
    });
  });

  group('models, errors, opt-in, fallback', () {
    testWidgets('Fetch models fills a dropdown and picking one sets the model id', (tester) async {
      await _pump(tester, FakeLlmService(_config()));
      await _choose(tester, 'Custom OpenAI-compatible');
      await tester.enterText(_urlField, 'https://my.example/v1');
      await tester.tap(find.text('Fetch models'));
      await tester.pumpAndSettle();
      expect(find.text('Available models (2)'), findsOneWidget);
      await tester.tap(find.text('Available models (2)'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('model-b').last);
      await tester.pumpAndSettle();
      expect(tester.widget<TextField>(_modelField).controller!.text, 'model-b');
      // free text still works
      await tester.enterText(_modelField, 'typed-by-hand');
      expect(tester.widget<TextField>(_modelField).controller!.text, 'typed-by-hand');
    });

    testWidgets('fetch-models failure is shown, not swallowed', (tester) async {
      final svc = FakeLlmService(_config())
        ..modelsResult = const LlmModelsResult(ok: false, errorClass: 'wrong_url', message: 'Wrong base URL.');
      await _pump(tester, svc);
      await _choose(tester, 'Custom OpenAI-compatible');
      await tester.enterText(_urlField, 'https://my.example/v1');
      await tester.tap(find.text('Fetch models'));
      await tester.pumpAndSettle();
      expect(find.text('Wrong base URL.'), findsOneWidget);
    });

    testWidgets('a backend rejection on Save is displayed', (tester) async {
      final svc = FakeLlmService(_config())
        ..saveError = const LlmConfigException('Base URL must start with http:// or https://.', field: 'base_url');
      await _pump(tester, svc);
      await _choose(tester, 'Custom OpenAI-compatible');
      await tester.enterText(_urlField, 'ftp://nope');
      await tester.enterText(_modelField, 'x');
      await tester.tap(find.text('Save'));
      await tester.pumpAndSettle();
      expect(find.text('Base URL must start with http:// or https://.'), findsOneWidget);
    });

    testWidgets('enabling the remote opt-in needs an in-app confirmation', (tester) async {
      final svc = FakeLlmService(_config());
      await _pump(tester, svc);
      await _choose(tester, 'OpenAI');
      await tester.tap(find.byKey(const ValueKey('ai-optin-checkbox')));
      await tester.pumpAndSettle();
      expect(find.text('Send project data to a remote provider?'), findsOneWidget);
      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();
      expect(tester.widget<Checkbox>(find.byKey(const ValueKey('ai-optin-checkbox'))).value, isFalse);

      await tester.tap(find.byKey(const ValueKey('ai-optin-checkbox')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('I understand, allow'));
      await tester.pumpAndSettle();
      expect(tester.widget<Checkbox>(find.byKey(const ValueKey('ai-optin-checkbox'))).value, isTrue);

      await tester.enterText(_keyField, _canary);
      await tester.enterText(_modelField, 'm');
      await tester.tap(find.text('Save'));
      await tester.pumpAndSettle();
      expect(svc.saves.single.optIn, isTrue);
    });

    testWidgets('fallback chain can be edited', (tester) async {
      await _pump(tester, FakeLlmService(_config()));
      expect(find.byKey(const ValueKey('ai-fallback-chip-ollama')), findsOneWidget);
      tester.widget<InputChip>(find.byKey(const ValueKey('ai-fallback-chip-ollama'))).onDeleted!();
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('ai-fallback-chip-ollama')), findsNothing);
      await tester.tap(find.byKey(const ValueKey('ai-fallback-add')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Ollama (local)').last);
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('ai-fallback-chip-ollama')), findsWidgets);
    });
  });

  group('active provider and mode badge', () {
    test('offline and mock are never presented as live', () {
      expect(effectiveModeId(_config(provider: 'mock')), 'live_offline_ai');
      expect(effectiveModeId(_config(provider: 'ollama')), 'live_local_ai');
      const ready = {'openai': LlmProviderView(model: 'm', keySet: true, keyHint: '…1234', keySource: 'saved')};
      expect(effectiveModeId(_config(provider: 'openai', views: ready, optIn: true)), 'live');
      // remote but not opted in, or without a key: scans fall back, so not live
      expect(effectiveModeId(_config(provider: 'openai', views: ready, optIn: false)), 'live_offline_ai');
      expect(effectiveModeId(_config(provider: 'openai', optIn: true)), 'live_offline_ai');
      expect(effectiveModeLabel('live_offline_ai'), isNot('LIVE'));
    });

    testWidgets('header shows the active provider, model and the shared badge', (tester) async {
      final svc = FakeLlmService(_config(
        provider: 'openai',
        optIn: true,
        views: const {
          'openai': LlmProviderView(model: 'some-model', keySet: true, keyHint: '…1234', keySource: 'saved'),
        },
      ));
      await _pump(tester, svc);
      expect(find.text('Active: OpenAI · some-model'), findsOneWidget);
      expect(find.byType(ModeBadge), findsOneWidget);
      expect(tester.widget<ModeBadge>(find.byType(ModeBadge)).modeId, 'live');
    });

    testWidgets('load failure shows an error with Retry', (tester) async {
      final svc = _FailingService();
      tester.view.physicalSize = const Size(1000, 2000);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      await tester.pumpWidget(
        ProviderScope(
          overrides: [llmConfigServiceProvider.overrideWithValue(svc)],
          child: MaterialApp(
            theme: AppTheme.dark,
            home: const Scaffold(body: SingleChildScrollView(child: AiProviderCard())),
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('Could not reach the ClairSec backend. Is it running?'), findsOneWidget);
      expect(find.text('Retry'), findsOneWidget);
    });
  });
}

class _FailingService extends LlmConfigService {
  @override
  Future<LlmConfig> fetch() async =>
      throw const LlmConfigException('Could not reach the ClairSec backend. Is it running?');
}
