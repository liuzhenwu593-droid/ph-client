// Retry behaviour for the shared fetch/parse path (v0.2.12).
//
// The server is flaky: the same call sometimes returns JSON, sometimes
// an HTML page, sometimes drops the connection. These tests cover the
// retry loop ([fetchWithRetry]), the HTML-vs-JSON detection
// ([decodeJsonBody]) and the end-to-end wiring through [directSearch]
// against a local fake server — no real network, no adult site.
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:ph_player/ph_api.dart' as api;
import 'package:ph_player/ph_parse.dart' as direct;

void main() {
  group('fetchWithRetry', () {
    test('succeeds first try without retrying', () async {
      var attempts = 0;
      final result = await direct.fetchWithRetry(() async {
        attempts++;
        return 'ok';
      }, backoff: (_) => Duration.zero);
      expect(result, 'ok');
      expect(attempts, 1);
    });

    test('disconnect then success', () async {
      var attempts = 0;
      final result = await direct.fetchWithRetry(() async {
        attempts++;
        if (attempts == 1) {
          throw SocketException('Connection reset by peer');
        }
        return 'ok';
      }, backoff: (_) => Duration.zero);
      expect(result, 'ok');
      expect(attempts, 2);
    });

    test('HTML response then JSON succeeds', () async {
      var attempts = 0;
      final result = await direct.fetchWithRetry(() async {
        attempts++;
        if (attempts == 1) {
          // What decodeJsonBody throws for an HTML page.
          throw direct.TransientFetchException('服务器返回了网页不是数据');
        }
        return 'ok';
      }, backoff: (_) => Duration.zero);
      expect(result, 'ok');
      expect(attempts, 2);
    });

    test('transient failure 3x surfaces the plain reason', () async {
      var attempts = 0;
      await expectLater(
        direct.fetchWithRetry(() async {
          attempts++;
          throw SocketException('Connection reset by peer');
        }, backoff: (_) => Duration.zero),
        throwsA(
          isA<direct.TransientFetchException>().having(
            (e) => e.message,
            'message',
            '连接断开',
          ),
        ),
      );
      expect(attempts, 3);
    });

    test('backoff is ~1s then ~2s', () async {
      final delays = <Duration>[];
      await expectLater(
        direct.fetchWithRetry(() async {
          throw SocketException('down');
        }, backoff: (i) {
          final d = Duration(seconds: 1 << i);
          delays.add(d);
          return Duration.zero;
        }),
        throwsA(isA<direct.TransientFetchException>()),
      );
      expect(delays, const [
        Duration(seconds: 1),
        Duration(seconds: 2),
      ]);
    });

    test('ApiNoVideosException is a valid answer, never retried', () async {
      var attempts = 0;
      await expectLater(
        direct.fetchWithRetry(() async {
          attempts++;
          throw direct.ApiNoVideosException('No Videos found!');
        }, backoff: (_) => Duration.zero),
        throwsA(isA<direct.ApiNoVideosException>()),
      );
      expect(attempts, 1);
    });

    test('layout ParseException is not retried by default', () async {
      var attempts = 0;
      await expectLater(
        direct.fetchWithRetry(() async {
          attempts++;
          throw direct.ParseException('videoListSearchResults not found');
        }, backoff: (_) => Duration.zero),
        throwsA(isA<direct.ParseException>()),
      );
      expect(attempts, 1);
    });

    test(
      'layout ParseException is retried for site pages (retryParseErrors)',
      () async {
        var attempts = 0;
        await expectLater(
          direct.fetchWithRetry(() async {
            attempts++;
            throw direct.ParseException('videoListSearchResults not found');
          }, retryParseErrors: true, backoff: (_) => Duration.zero),
          throwsA(isA<direct.ParseException>()),
        );
        expect(attempts, 3);
      },
    );
  });

  group('decodeJsonBody', () {
    test('valid JSON decodes', () {
      final data = direct.decodeJsonBody('{"videos": []}');
      expect(data, isA<Map>());
      expect((data as Map)['videos'], isEmpty);
    });

    test('HTML page is a transient wrong-content failure', () {
      expect(
        () => direct.decodeJsonBody('<!DOCTYPE html><html></html>'),
        throwsA(
          isA<direct.TransientFetchException>().having(
            (e) => e.message,
            'message',
            '服务器返回了网页不是数据',
          ),
        ),
      );
    });

    test('leading whitespace before HTML is still detected', () {
      expect(
        () => direct.decodeJsonBody('\n  <html><body>challenge</body></html>'),
        throwsA(isA<direct.TransientFetchException>()),
      );
    });

    test('malformed JSON is a transient wrong-content failure', () {
      expect(
        () => direct.decodeJsonBody('{not json'),
        throwsA(
          isA<direct.TransientFetchException>().having(
            (e) => e.message,
            'message',
            '服务器返回了网页不是数据',
          ),
        ),
      );
    });
  });

  group('friendlyError', () {
    test('transient failure keeps its plain reason', () {
      final e = api.friendlyError(
        direct.TransientFetchException('服务器返回了网页不是数据'),
      );
      expect(e.message, '服务器返回了网页不是数据，请重试');
    });

    test('disconnect keeps its plain reason', () {
      final e = api.friendlyError(
        direct.TransientFetchException('连接断开'),
      );
      expect(e.message, '连接断开，请重试');
    });

    test('no-videos answer becomes 没有找到视频', () {
      final e = api.friendlyError(
        direct.ApiNoVideosException('No Videos found!'),
      );
      expect(e.message, '没有找到视频');
    });

    test('anything else stays the generic line', () {
      final e = api.friendlyError(
        direct.ParseException('videoListSearchResults not found'),
      );
      expect(e.message, '加载失败，请重试');
    });

    test('ApiException passes through unchanged', () {
      final original = api.ApiException('加载失败，请重试');
      expect(identical(api.friendlyError(original), original), isTrue);
    });
  });

  group('directSearch against a local fake server', () {
    late HttpServer server;
    late String baseUrl;
    var requests = 0;

    setUp(() async {
      requests = 0;
      server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      baseUrl = 'http://127.0.0.1:${server.port}';
    });

    tearDown(() async {
      await server.close(force: true);
    });

    const videosJson =
        '{"videos": [{"viewkey": "abc123", "title": "Test", '
        '"duration": "10:00", "views": 5, "rating": 80, '
        '"thumb": "", "url": ""}]}';
    const htmlBody = '<!DOCTYPE html><html><body>challenge</body></html>';

    test('HTML response then JSON succeeds', () async {
      server.listen((request) async {
        requests++;
        request.response.headers.contentType = ContentType.html;
        if (requests == 1) {
          request.response.write(htmlBody);
        } else {
          request.response.headers.contentType = ContentType.json;
          request.response.write(videosJson);
        }
        await request.response.close();
      });
      final items = await direct.directSearch(
        'test',
        period: '',
        baseUrl: baseUrl,
      );
      expect(items, hasLength(1));
      expect(items.first.viewkey, 'abc123');
      expect(requests, 2);
    });

    test('HTML 3x surfaces the plain reason', () async {
      server.listen((request) async {
        requests++;
        request.response.headers.contentType = ContentType.html;
        request.response.write(htmlBody);
        await request.response.close();
      });
      await expectLater(
        direct.directSearch('test', period: '', baseUrl: baseUrl),
        throwsA(
          isA<direct.TransientFetchException>().having(
            (e) => e.message,
            'message',
            '服务器返回了网页不是数据',
          ),
        ),
      );
      expect(requests, 3);
    });

    test('disconnect then success', () async {
      server.listen((request) async {
        requests++;
        if (requests == 1) {
          // Drop the connection mid-request: no status line, no body.
          final socket = await request.response.detachSocket();
          socket.destroy();
          return;
        }
        request.response.headers.contentType = ContentType.json;
        request.response.write(videosJson);
        await request.response.close();
      });
      final items = await direct.directSearch(
        'test',
        period: '',
        baseUrl: baseUrl,
      );
      expect(items, hasLength(1));
      expect(requests, 2);
    });
  });
}
