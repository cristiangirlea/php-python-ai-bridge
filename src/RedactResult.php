<?php

declare(strict_types=1);

namespace PhpAiBridge;

final readonly class RedactResult
{
    /** @param list<array{start: int, end: int, label: string, source: string, score: int|float}> $spans */
    private function __construct(public string $text, public array $spans, public string $model) {}

    /** Pass the original text so span offsets, counted in code points, can be checked against it. */
    public static function fromJob(Job $job, string $original): self
    {
        if ($job->task !== 'redact' || $job->status !== 'succeeded') {
            throw new BridgeException('Redaction has not succeeded', 'task_not_succeeded');
        }
        $result = $job->result;
        if (!is_string($result['model'] ?? null) || $result['model'] === ''
            || !is_string($result['text'] ?? null) || $result['text'] === ''
            || !is_array($result['spans'] ?? null) || !array_is_list($result['spans'])
        ) {
            throw new BridgeException('Invalid redaction response', 'invalid_response');
        }
        // Byte offset of every code point, counted as Client::codePoints() counts them, plus the end.
        preg_match_all('/[^\x80-\xBF]/', $original, $starts, PREG_OFFSET_CAPTURE);
        $offsets = [...array_column($starts[0], 1), strlen($original)];
        $length = count($offsets) - 1;
        // Continuation bytes before the first lead byte belong to code point 0, so none are left out.
        $offsets[0] = 0;
        $cursor = 0;
        $masked = '';
        foreach ($result['spans'] as $span) {
            if (!is_array($span)) {
                throw new BridgeException('Invalid redaction span', 'invalid_response');
            }
            $start = $span['start'] ?? null;
            $end = $span['end'] ?? null;
            $score = $span['score'] ?? null;
            // Spans are sorted, disjoint and inside the original text; a label or source is never empty.
            if (!is_int($start) || !is_int($end) || $start < $cursor || $start >= $end || $end > $length
                || !is_string($span['label'] ?? null) || $span['label'] === ''
                || !is_string($span['source'] ?? null) || $span['source'] === ''
                || (!is_int($score) && !is_float($score)) || !is_finite((float) $score) || $score < 0 || $score > 1
            ) {
                throw new BridgeException('Invalid redaction span', 'invalid_response');
            }
            $masked .= substr($original, $offsets[$cursor], $offsets[$start] - $offsets[$cursor]) . '[' . $span['label'] . ']';
            $cursor = $end;
        }
        // The text must be the original with each span replaced by [LABEL], so nothing a span covers comes back.
        if ($result['text'] !== $masked . substr($original, $offsets[$cursor])) {
            throw new BridgeException('Redacted text does not match its spans', 'invalid_response');
        }
        /** @var list<array{start: int, end: int, label: string, source: string, score: int|float}> $spans checked above */
        $spans = $result['spans'];
        return new self($result['text'], $spans, $result['model']);
    }
}
