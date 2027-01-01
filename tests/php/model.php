<?php

declare(strict_types=1);

require dirname(__DIR__, 2) . '/examples/bootstrap.php';

use PhpAiBridge\BridgeException;
use PhpAiBridge\ClassifyResult;
use PhpAiBridge\Client;
use PhpAiBridge\EmbedResult;
use PhpAiBridge\RedactBatchResult;
use PhpAiBridge\RedactResult;
use PhpAiBridge\RerankResult;

$client = new Client(getenv('BRIDGE_URL') ?: 'http://model-worker:8090', getenv('BRIDGE_TOKEN') ?: '');
$deadline = microtime(true) + 60;
do {
    try {
        // GET is safe to retry; a submission with an uncertain result is not.
        $client->get(str_repeat('0', 32));
    } catch (BridgeException $error) {
        if ($error->httpStatus === 404) {
            break;
        }
        if (microtime(true) >= $deadline) {
            throw $error;
        }
        usleep(100000);
    }
} while (true);

$cases = [
    ['What is the capital of France?', ['Bananas are yellow fruit.', 'Paris is the capital of France.', 'A car has four wheels.'], 1],
    ['Which animal barks?', ['Dogs communicate by barking.', 'Whales live in the ocean.', 'Paris is a city.'], 0],
];
foreach ($cases as [$query, $documents, $expected]) {
    $job = $client->submitRerank($query, $documents, 60000);
    $result = RerankResult::fromJob($client->wait($job->id, 60000), count($documents));
    if ($result->model !== 'cross-encoder/ms-marco-TinyBERT-L2-v2' || $result->rankings[0]['index'] !== $expected) {
        throw new RuntimeException('Real model smoke case failed');
    }
}
// Batched scoring: 70 documents in batches of 32, 32 and 6, the relevant one at 40 in the second batch.
// Distractors range from a few words to several hundred, so padding widths differ widely between batches.
$france = ['Bananas are yellow fruit.', 'Paris is the capital of France.', 'A car has four wheels.'];
$query = 'What is the capital of France?';
$words = ['gardening', 'tomatoes', 'rainfall', 'recipes', 'compost', 'seedlings'];
$documents = [];
for ($i = 0; $i < 70; ++$i) {
    $length = 3 + ($i * 37) % 290;
    $documents[] = implode(' ', array_map(static fn (int $j): string => $words[$j % 6], range(0, $length - 1))) . " note {$i}.";
}
[$documents[5], $documents[40], $documents[66]] = $france;
$scores = static fn (RerankResult $result): array => array_column($result->rankings, 'score', 'index');
$job = $client->submitRerank($query, $france, 60000);
$alone = $scores(RerankResult::fromJob($client->wait($job->id, 60000), 3));
$job = $client->submitRerank($query, $documents, 120000);
$finished = $client->wait($job->id, 120000);
if ($finished->progress != ['completed' => 70, 'total' => 70]) {
    throw new RuntimeException('Batched ranking did not report progress ending on the total');
}
$batched = RerankResult::fromJob($finished, 70);
$together = $scores($batched);
if ($batched->rankings[0]['index'] !== 40) {
    throw new RuntimeException('Batched ranking smoke case failed: ' . json_encode(array_slice($batched->rankings, 0, 3)));
}
$indexes = [5, 40, 66];
foreach ($indexes as $position => $index) {
    if (abs($alone[$position] - $together[$index]) >= 1e-3) {
        throw new RuntimeException("Batched score differs from the unbatched score for document {$index}");
    }
}
$aloneOrder = $togetherOrder = [0, 1, 2];
usort($aloneOrder, static fn (int $a, int $b): int => $alone[$b] <=> $alone[$a]);
usort($togetherOrder, static fn (int $a, int $b): int => $together[$indexes[$b]] <=> $together[$indexes[$a]]);
if ($aloneOrder !== $togetherOrder) {
    throw new RuntimeException('Batched scoring changed the order of the three documents');
}
$texts = ['A dog barks loudly.', 'Puppies make barking noises.', 'The stock market fell today.'];
$job = $client->submitEmbed($texts, 60000);
$embedding = EmbedResult::fromJob($client->wait($job->id, 60000), count($texts));
$dot = static fn (array $a, array $b): float => array_sum(array_map(static fn ($x, $y) => $x * $y, $a, $b));
if ($embedding->model !== 'sentence-transformers/all-MiniLM-L6-v2' || $embedding->dimensions !== 384
    || $dot($embedding->vectors[0], $embedding->vectors[1]) <= $dot($embedding->vectors[0], $embedding->vectors[2])
) {
    throw new RuntimeException('Real embedding smoke case failed');
}
// The leading dash is one code point of three bytes: byte-based model offsets would misplace every mask.
$text = "\u{2014} John Smith wrote to john@example.com about Berlin.";
$job = $client->submitRedact($text, ['PER', 'LOC'], timeoutMs: 60000);
$redaction = RedactResult::fromJob($client->wait($job->id, 60000), $text);
if ($redaction->model !== 'Xenova/bert-base-NER:int8+Xenova/bert-base-NER-uncased:int8'
    || $redaction->text !== "\u{2014} [PER] wrote to [EMAIL] about [LOC]."
    || array_column($redaction->spans, 'source') !== ['model:PER', 'rule:email', 'model:LOC']
) {
    throw new RuntimeException('Real NER smoke case failed: ' . json_encode($redaction->spans));
}
// Lower-case names in a sentence that holds a capital: only the uncased model masks them, and only if it reads each
// of its labels in the right order (tests/model_cases.py).
$text = 'I spoke with esperanza in lisbon, she works for brightline insurance.';
$job = $client->submitRedact($text, ['PER', 'ORG', 'LOC'], 0.5, 60000);
$redaction = RedactResult::fromJob($client->wait($job->id, 60000), $text);
if ($redaction->text !== 'I spoke with [PER] in [LOC], she works for [ORG].'
    || array_column($redaction->spans, 'source') !== ['model:PER', 'model:LOC', 'model:ORG']
) {
    throw new RuntimeException('Uncased NER smoke case failed: ' . json_encode($redaction->spans));
}
$clean = 'The weather is nice today and the meeting starts at noon.';
$job = $client->submitRedact($clean, timeoutMs: 60000);
if (RedactResult::fromJob($client->wait($job->id, 60000), $clean)->spans !== []) {
    throw new RuntimeException('Real NER smoke case produced spans on clean text');
}
// The first and the last text again as one batch: each is masked as it was alone, in order.
$texts = ["\u{2014} John Smith wrote to john@example.com about Berlin.", $clean];
$job = $client->submitRedactBatch($texts, ['PER', 'LOC'], timeoutMs: 60000);
$batch = RedactBatchResult::fromJob($client->wait($job->id, 60000), $texts);
if ($batch->model !== 'Xenova/bert-base-NER:int8+Xenova/bert-base-NER-uncased:int8'
    || $batch->results[0]->text !== "\u{2014} [PER] wrote to [EMAIL] about [LOC]."
    || array_column($batch->results[0]->spans, 'source') !== ['model:PER', 'rule:email', 'model:LOC']
    || $batch->results[1]->text !== $clean || $batch->results[1]->spans !== []
) {
    throw new RuntimeException('Real NER batch smoke case failed: ' . json_encode([$batch->results[0]->spans, $batch->results[1]->spans]));
}
// One text per label, none in doubt (tests/model_cases.py): a wrong label order would misname at least two.
$texts = ['I love this, it is wonderful!', 'The meeting starts at noon on Tuesday.', 'This is the worst service I have ever used.'];
$job = $client->submitClassify($texts, 60000);
$done = $client->wait($job->id, 60000);
$classification = ClassifyResult::fromJob($done, count($texts));
if ($classification->model !== 'cristiangirlea/twitter-roberta-base-sentiment-latest-onnx-int8:int8'
    || array_column($classification->results, 'label') !== ['positive', 'neutral', 'negative']
    || array_filter($classification->results, static fn (array $entry): bool => $entry['score'] <= 0.5) !== []
    || $done->progress !== ['completed' => 3, 'total' => 3]
) {
    throw new RuntimeException('Real classification smoke case failed: ' . json_encode($classification->results));
}
// The same job again, then a text alone and in other company, non-ASCII and astral included: every answer is the first.
$again = ClassifyResult::fromJob($client->wait($client->submitClassify($texts, 60000)->id, 60000), count($texts));
$alone = ClassifyResult::fromJob($client->wait($client->submitClassify([$texts[1]], 60000)->id, 60000), 1);
$mixed = [$texts[2], "caf\u{e9} \u{1F600} \u{4F60}\u{597D}", "\u{200B}", $texts[0]];
$company = ClassifyResult::fromJob($client->wait($client->submitClassify($mixed, 60000)->id, 60000), count($mixed));
if ($again->results !== $classification->results || $alone->results !== [$classification->results[1]]
    || $company->results[0] !== $classification->results[2] || $company->results[3] !== $classification->results[0]
) {
    throw new RuntimeException('Real classification is not repeatable: ' . json_encode([$again->results, $alone->results, $company->results]));
}
// The largest batch, every text far past the model's 512 tokens: all are truncated, none is refused, and equal texts
// get equal answers wherever they stand in the batch.
$long = array_fill(0, 32, substr(str_repeat('The parcel was late and the box was damaged. ', 140), 0, 6000));
$job = $client->submitClassify($long, 120000);
$done = $client->wait($job->id, 120000);
$truncated = ClassifyResult::fromJob($done, 32);
if (count(array_unique(array_map('json_encode', $truncated->results))) !== 1 || $truncated->results[0]['label'] !== 'negative'
    || $done->progress !== ['completed' => 32, 'total' => 32]
) {
    throw new RuntimeException('Real classification of a truncating batch failed: ' . json_encode($truncated->results[0]));
}
echo "PASS: 2 real ONNX ranking cases, a 70-document batched ranking with score parity, 1 embedding case, 3 redaction cases, 1 redaction batch and 3 classification cases through the PHP client\n";
