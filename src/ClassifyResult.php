<?php

declare(strict_types=1);

namespace PhpAiBridge;

final readonly class ClassifyResult
{
    /** Every label a result may carry. */
    public const LABELS = ['positive', 'neutral', 'negative'];

    /** @param list<array{label: string, score: int|float}> $results one per text, in submission order */
    private function __construct(public array $results, public string $model) {}

    /** Pass the number of texts that were submitted so the response is checked against it. */
    public static function fromJob(Job $job, int $textCount): self
    {
        if ($job->task !== 'classify' || $job->status !== 'succeeded') {
            throw new BridgeException('Classification has not succeeded', 'task_not_succeeded');
        }
        $result = $job->result;
        if ($textCount < 1 || $textCount > Client::MAX_TEXTS
            || !is_string($result['model'] ?? null) || $result['model'] === ''
            || !is_array($result['results'] ?? null) || !array_is_list($result['results'])
            || count($result['results']) !== $textCount
        ) {
            throw new BridgeException('Invalid classification response', 'invalid_response');
        }
        $results = [];
        foreach ($result['results'] as $entry) {
            if (!is_array($entry)) {
                throw new BridgeException('Invalid classification', 'invalid_response');
            }
            $label = $entry['label'] ?? null;
            $score = $entry['score'] ?? null;
            // The score is the largest of three probabilities, rounded to four decimals, so it lies in 0.3333..1;
            // the label is one of the three, exactly.
            if (!in_array($label, self::LABELS, true)
                || (!is_int($score) && !is_float($score)) || !is_finite((float) $score) || $score < 0.3333 || $score > 1
            ) {
                throw new BridgeException('Invalid classification', 'invalid_response');
            }
            // Any other key an entry carries is ignored, as the other results ignore extra keys.
            $results[] = ['label' => $label, 'score' => $score];
        }
        return new self($results, $result['model']);
    }
}
