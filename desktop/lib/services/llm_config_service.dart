import 'package:dio/dio.dart';

import '../models/llm_config.dart';
import 'api_client.dart';

/// A rejected or failed AI provider request. [message] is safe to show: it never
/// contains an API key (the backend scrubs them and this class never sees one).
class LlmConfigException implements Exception {
  const LlmConfigException(this.message, {this.field});

  final String message;
  final String? field;

  @override
  String toString() => message;
}

/// Talks to /api/system/llm/* (GET/PUT config, POST models, POST test).
/// Tests override [llmConfigServiceProvider] with a fake subclass.
class LlmConfigService {
  const LlmConfigService();

  Future<LlmConfig> fetch() async {
    try {
      final resp = await apiClient.get('/api/system/llm/config');
      return LlmConfig.fromJson((resp.data as Map).cast<String, dynamic>());
    } on DioException catch (e) {
      throw _toException(e);
    }
  }

  /// [apiKey] empty keeps the saved key; [clearKey] removes it.
  Future<LlmConfig> save({
    required String provider,
    String? model,
    String? baseUrl,
    String? apiKey,
    bool clearKey = false,
    List<String>? fallbackChain,
    bool? remoteOptIn,
  }) async {
    final body = <String, dynamic>{
      'provider': provider,
      if (model != null && model.isNotEmpty) 'model': model,
      if (baseUrl != null && baseUrl.isNotEmpty) 'base_url': baseUrl,
      if (apiKey != null && apiKey.isNotEmpty) 'api_key': apiKey,
      if (clearKey) 'clear_key': true,
      'fallback_chain': ?fallbackChain,
      'remote_opt_in': ?remoteOptIn,
    };
    try {
      final resp = await apiClient.put('/api/system/llm/config', data: body);
      return LlmConfig.fromJson((resp.data as Map).cast<String, dynamic>());
    } on DioException catch (e) {
      throw _toException(e);
    }
  }

  Future<LlmModelsResult> fetchModels({
    required String provider,
    String? baseUrl,
    String? apiKey,
  }) async {
    try {
      final resp = await apiClient.post(
        '/api/system/llm/models',
        data: _probeBody(provider: provider, baseUrl: baseUrl, apiKey: apiKey),
      );
      return LlmModelsResult.fromJson((resp.data as Map).cast<String, dynamic>());
    } on DioException catch (e) {
      throw _toException(e);
    }
  }

  Future<LlmTestResult> testConnection({
    required String provider,
    String? model,
    String? baseUrl,
    String? apiKey,
  }) async {
    try {
      final resp = await apiClient.post(
        '/api/system/llm/test',
        data: _probeBody(provider: provider, model: model, baseUrl: baseUrl, apiKey: apiKey),
        options: Options(receiveTimeout: const Duration(seconds: 40)),
      );
      return LlmTestResult.fromJson((resp.data as Map).cast<String, dynamic>());
    } on DioException catch (e) {
      throw _toException(e);
    }
  }

  Map<String, dynamic> _probeBody({
    required String provider,
    String? model,
    String? baseUrl,
    String? apiKey,
  }) =>
      {
        'provider': provider,
        if (model != null && model.isNotEmpty) 'model': model,
        if (baseUrl != null && baseUrl.isNotEmpty) 'base_url': baseUrl,
        if (apiKey != null && apiKey.isNotEmpty) 'api_key': apiKey,
      };

  LlmConfigException _toException(DioException e) {
    final inner = e.error;
    if (inner is AuthTokenException) return LlmConfigException(inner.message);
    final data = e.response?.data;
    if (data is Map) {
      final detail = data['detail'];
      if (detail is Map) {
        return LlmConfigException(
          (detail['message'] ?? 'The request was rejected.').toString(),
          field: detail['field']?.toString(),
        );
      }
      if (detail is List && detail.isNotEmpty && detail.first is Map) {
        final first = (detail.first as Map);
        final loc = first['loc'];
        return LlmConfigException(
          (first['msg'] ?? 'The request was rejected.').toString(),
          field: loc is List && loc.isNotEmpty ? loc.last.toString() : null,
        );
      }
      if (detail is String) return LlmConfigException(detail);
    }
    return const LlmConfigException('Could not reach the ClairSec backend. Is it running?');
  }
}
