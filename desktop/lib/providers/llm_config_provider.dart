import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../services/llm_config_service.dart';

/// The AI provider configuration API. Override in tests with a fake service.
final llmConfigServiceProvider = Provider<LlmConfigService>((ref) => const LlmConfigService());
