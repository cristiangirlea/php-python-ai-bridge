<?php

declare(strict_types=1);

namespace PhpAiBridge;

final readonly class RedactBatchResult
{
    /** @param list<RedactResult> $results */
    private function __construct(public array $results, public string $model) {}

    /**
     * Pass the original texts in submission order: every entry's spans are checked against its own text.
     *
     * @param array<mixed> $originals
     */
    public static function fromJob(Job $job, array $originals): self
    {
        if ($job->task !== 'redact' || $job->status !== 'succeeded') {
            throw new BridgeException('Redaction has not succeeded', 'task_not_succeeded');
        }
        $model = $job->result['model'] ?? null;
        $entries = $job->result['results'] ?? null;
        if (!array_is_list($originals) || count($originals) < 1 || count($originals) > Client::MAX_TEXTS
            || !is_string($model) || $model === ''
            || !is_array($entries) || !array_is_list($entries) || count($entries) !== count($originals)
        ) {
            throw new BridgeException('Invalid redaction response', 'invalid_response');
        }
        $results = [];
        foreach ($entries as $index => $entry) {
            $original = $originals[$index];
            if (!is_array($entry) || !is_string($original)) {
                throw new BridgeException('Invalid redaction response', 'invalid_response');
            }
            // Each entry is read as the single-text result it stands for, so one set of span rules serves both.
            $single = ['model' => $model, 'text' => $entry['text'] ?? null, 'spans' => $entry['spans'] ?? null];
            $results[] = RedactResult::fromJob(Job::fromArray(['result' => $single] + $job->toArray()), $original);
        }
        return new self($results, $model);
    }
}
