<?php

declare(strict_types=1);

require dirname(__DIR__) . '/bootstrap.php';

use PhpAiBridge\BridgeException;
use PhpAiBridge\Client;

// A trusted, single-user demo. A real application must enforce user/job ownership.
$client = new Client(getenv('BRIDGE_URL') ?: 'http://worker:8090', getenv('BRIDGE_TOKEN') ?: '');
$handled = 0;
$handler = static function () use ($client, &$handled): void {
    ++$handled;
    header('Content-Type: application/json');
    header('Cache-Control: no-store');
    header('X-Demo-Worker-Requests: ' . $handled);
    try {
        $method = $_SERVER['REQUEST_METHOD'];
        /** @var string $uri every web SAPI sets it */
        $uri = $_SERVER['REQUEST_URI'];
        $path = parse_url($uri, PHP_URL_PATH);
        if ($method === 'GET' && $path === '/healthz') {
            echo json_encode(['status' => 'ok']);
            return;
        }
        if ($method === 'POST' && in_array($path, ['/rerank', '/embed', '/redact', '/classify'], true)) {
            $raw = file_get_contents('php://input', false, null, 0, 262145);
            if ($raw === false || strlen($raw) > 262144) {
                http_response_code(413);
                echo json_encode(['error' => 'request_too_large']);
                return;
            }
            $body = json_decode($raw, true, 32, JSON_THROW_ON_ERROR);
            if (!is_array($body)) {
                throw new InvalidArgumentException('Invalid input');
            }
            if ($path === '/embed') {
                if (!is_array($body['texts'] ?? null)) {
                    throw new InvalidArgumentException('Invalid embed input');
                }
                $job = $client->submitEmbed($body['texts']);
            } elseif ($path === '/classify') {
                // An object with numeric keys decodes to the same PHP array as a list; only a JSON array is one.
                $strict = json_decode($raw, false, 32, JSON_THROW_ON_ERROR);
                // Only texts: the worker refuses any other field, so it is refused here too, not dropped.
                if (count($body) !== 1 || !is_array($body['texts'] ?? null) || !$strict instanceof stdClass || !is_array($strict->texts ?? null)) {
                    throw new InvalidArgumentException('Invalid classify input');
                }
                $job = $client->submitClassify($body['texts']);
            } elseif ($path === '/redact') {
                // A present null is not absent and must fail like the worker would fail it.
                $entities = array_key_exists('entities', $body) ? $body['entities'] : ['PER'];
                $minScore = array_key_exists('min_score', $body) ? $body['min_score'] : 0.85;
                // One text or a list of texts, never both: the worker takes exactly one of the two.
                if (array_key_exists('text', $body) === array_key_exists('texts', $body)
                    || !is_array($entities) || (!is_int($minScore) && !is_float($minScore))
                ) {
                    throw new InvalidArgumentException('Invalid redact input');
                }
                // An object with numeric keys decodes to the same PHP array as a list; only a JSON array is one.
                $strict = json_decode($raw, false, 32, JSON_THROW_ON_ERROR);
                if (is_array($body['texts'] ?? null) && $strict instanceof stdClass && is_array($strict->texts ?? null)) {
                    $job = $client->submitRedactBatch($body['texts'], $entities, (float) $minScore);
                } elseif (is_string($body['text'] ?? null)) {
                    $job = $client->submitRedact($body['text'], $entities, (float) $minScore);
                } else {
                    throw new InvalidArgumentException('Invalid redact input');
                }
            } else {
                if (!is_string($body['query'] ?? null) || !is_array($body['documents'] ?? null)) {
                    throw new InvalidArgumentException('Invalid rerank input');
                }
                // An explicit null is present, not absent, and must fail like the worker would fail it.
                if (array_key_exists('top_k', $body) && !is_int($body['top_k'])) {
                    throw new InvalidArgumentException('top_k must be an integer');
                }
                $job = $client->submitRerank($body['query'], $body['documents'], topK: $body['top_k'] ?? null);
            }
            http_response_code(202);
        } elseif (preg_match('#\A/jobs/((?:[a-z0-9][a-z0-9-]{0,15}-)?[a-f0-9]{32})(/cancel)?\z#', $path ?? '', $matches)) {
            if ($method === 'GET' && !isset($matches[2])) {
                $job = $client->get($matches[1]);
            } elseif ($method === 'POST' && isset($matches[2])) {
                $job = $client->cancel($matches[1]);
            } else {
                http_response_code(405);
                echo json_encode(['error' => 'method_not_allowed']);
                return;
            }
        } else {
            http_response_code(404);
            echo json_encode(['error' => 'not_found']);
            return;
        }
        echo json_encode($job->toArray(), JSON_THROW_ON_ERROR);
    } catch (JsonException | InvalidArgumentException) {
        http_response_code(400);
        echo json_encode(['error' => 'invalid_request']);
    } catch (BridgeException $error) {
        http_response_code(in_array($error->httpStatus, [400, 404, 413, 429], true) ? $error->httpStatus : 502);
        echo json_encode(['error' => $error->errorCode]);
    }
};

if (function_exists('frankenphp_handle_request')) {
    while (frankenphp_handle_request($handler)) {
        gc_collect_cycles();
    }
} else {
    $handler();
}
