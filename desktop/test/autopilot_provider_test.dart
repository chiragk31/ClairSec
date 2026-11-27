import 'dart:async';

import 'package:desktop/models/project.dart';
import 'package:desktop/providers/autopilot_provider.dart';
import 'package:desktop/providers/projects_provider.dart';
import 'package:desktop/services/projects_service.dart';
import 'package:fake_async/fake_async.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

class _Svc extends ProjectsService {
  final List<Completer<Map<String, dynamic>>> pipelineCalls = [];
  Object? cancelError;
  int cancelCalls = 0;
  Completer<Map<String, dynamic>>? startCompleter;

  @override
  Future<Map<String, dynamic>> startPipeline({
    String? projectId,
    Map<String, dynamic>? gitImport,
    String? name,
  }) {
    final c = startCompleter;
    if (c != null) return c.future;
    return Future.value({'pipeline_id': 'pipe-1', 'status': 'running'});
  }

  @override
  Future<Map<String, dynamic>> getPipeline(String pipelineId) {
    final c = Completer<Map<String, dynamic>>();
    pipelineCalls.add(c);
    return c.future;
  }

  @override
  Future<void> cancelPipeline(String pipelineId) async {
    cancelCalls++;
    final e = cancelError;
    if (e != null) throw e;
  }
}

ProjectRecord _project() => ProjectRecord(
      id: '00000000-0000-0000-0000-000000000001',
      name: 'demo',
      sourcePath: '/tmp/demo',
      validationStatus: 'valid',
      validationErrors: const [],
      dependencies: const [],
      isolationReady: true,
      createdAt: DateTime.now().toUtc(),
      updatedAt: DateTime.now().toUtc(),
    );

Map<String, dynamic> _poll(String status, {String? error, String? hint}) => {
      'status': status,
      'stages': {
        'import': {'status': 'completed'},
        'isolate': {'status': 'running'},
        'scan': {'status': 'pending'},
        'report': {'status': 'pending'},
      },
      'error': ?error,
      'fix_hint': ?hint,
    };

void main() {
  test('slow polls never overlap and a stale response cannot overwrite newer state', () {
    fakeAsync((async) {
      final svc = _Svc();
      final container = ProviderContainer(
        overrides: [projectsServiceProvider.overrideWithValue(svc)],
      );
      final notifier = container.read(autopilotProvider.notifier);
      notifier.startForProject(_project());
      async.flushMicrotasks();

      // Five ticks while the first getPipeline is still pending: only one request.
      async.elapse(const Duration(seconds: 5));
      expect(svc.pipelineCalls.length, 1, reason: 'in-flight guard must prevent overlap');

      svc.pipelineCalls[0].complete(_poll('running', error: 'first'));
      async.flushMicrotasks();
      expect(container.read(autopilotProvider).error, 'first');

      // Next tick issues exactly one more call.
      async.elapse(const Duration(seconds: 1));
      expect(svc.pipelineCalls.length, 2);

      // Restart the run while poll #2 is in flight: its late response is stale.
      notifier.startForProject(_project());
      async.flushMicrotasks();
      svc.pipelineCalls[1].complete(_poll('failed', error: 'stale'));
      async.flushMicrotasks();
      final st = container.read(autopilotProvider);
      expect(st.status, isNot('failed'));
      expect(st.error, isNull);

      container.dispose();
    });
  });

  test('a failed cancel keeps the pipeline active and surfaces the error', () {
    fakeAsync((async) {
      final svc = _Svc()..cancelError = Exception('server down');
      final container = ProviderContainer(
        overrides: [projectsServiceProvider.overrideWithValue(svc)],
      );
      final notifier = container.read(autopilotProvider.notifier);
      notifier.startForProject(_project());
      async.flushMicrotasks();

      bool? result;
      notifier.cancel().then((v) => result = v);
      async.flushMicrotasks();

      expect(result, isFalse);
      final st = container.read(autopilotProvider);
      expect(st.status, 'running', reason: 'must not claim cancelled when the call threw');
      expect(st.cancelError, contains('server down'));

      // Polling continues after a failed cancel.
      async.elapse(const Duration(seconds: 1));
      expect(svc.pipelineCalls, isNotEmpty);

      // A later successful cancel marks it cancelled and clears the error.
      svc.cancelError = null;
      notifier.cancel().then((v) => result = v);
      async.flushMicrotasks();
      expect(result, isTrue);
      expect(container.read(autopilotProvider).status, 'cancelled');
      expect(container.read(autopilotProvider).cancelError, isNull);

      container.dispose();
    });
  });

  test('polling clears error and fixHint when the server stops reporting them', () {
    fakeAsync((async) {
      final svc = _Svc();
      final container = ProviderContainer(
        overrides: [projectsServiceProvider.overrideWithValue(svc)],
      );
      container.read(autopilotProvider.notifier).startForProject(_project());
      async.flushMicrotasks();

      async.elapse(const Duration(seconds: 1));
      svc.pipelineCalls[0].complete(_poll('running', error: 'boom', hint: 'try X'));
      async.flushMicrotasks();
      expect(container.read(autopilotProvider).error, 'boom');
      expect(container.read(autopilotProvider).fixHint, 'try X');

      async.elapse(const Duration(seconds: 1));
      svc.pipelineCalls[1].complete(_poll('running'));
      async.flushMicrotasks();
      expect(container.read(autopilotProvider).error, isNull);
      expect(container.read(autopilotProvider).fixHint, isNull);

      container.dispose();
    });
  });

  test('copyWith can explicitly clear nullable fields', () {
    final s = AutopilotState(now: DateTime.now(), error: 'e', fixHint: 'h', scanId: 's');
    expect(s.copyWith().error, 'e');
    final cleared = s.copyWith(error: null, fixHint: null, scanId: null);
    expect(cleared.error, isNull);
    expect(cleared.fixHint, isNull);
    expect(cleared.scanId, isNull);
  });

  test('startForProject after dispose does not touch state', () {
    fakeAsync((async) {
      final svc = _Svc()..startCompleter = Completer();
      final container = ProviderContainer(
        overrides: [projectsServiceProvider.overrideWithValue(svc)],
      );
      final f = container.read(autopilotProvider.notifier).startForProject(_project());
      async.flushMicrotasks();
      container.dispose();
      svc.startCompleter!.complete({'pipeline_id': 'p', 'status': 'running'});
      Object? error;
      f.catchError((Object e) => error = e);
      async.flushMicrotasks();
      expect(error, isNull);
    });
  });
}
