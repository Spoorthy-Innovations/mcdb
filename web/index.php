<?php
declare(strict_types=1);

require __DIR__ . '/config.php';
require __DIR__ . '/layout.php';

$pdo = db();
$message = '';
$error = '';

if ($_SERVER['REQUEST_METHOD'] === 'POST') {
    $part = trim((string)($_POST['part_number'] ?? ''));
    $mfr = trim((string)($_POST['manufacturer'] ?? ''));
    $notes = trim((string)($_POST['notes'] ?? ''));

    if ($part === '') {
        $error = 'Part number is required.';
    } else {
        $stmt = $pdo->prepare(
            'INSERT INTO lookups (part_number, manufacturer, notes) VALUES (:part, :mfr, :notes)'
        );
        $stmt->execute([
            ':part' => $part,
            ':mfr' => $mfr,
            ':notes' => $notes,
        ]);
        header('Location: index.php?saved=1');
        exit;
    }
}

if (isset($_GET['saved'])) {
    $message = 'Saved lookup entry.';
}

$rows = $pdo->query(
    'SELECT id, part_number, manufacturer, notes, created_at
     FROM lookups
     ORDER BY id DESC
     LIMIT 50'
)->fetchAll();

render_header('Home');
?>

<h1>Home</h1>
<p class="sub">Quick notes and navigation into the master component catalog.</p>

<?php if ($message !== ''): ?>
    <div class="msg"><?= h($message) ?></div>
<?php endif; ?>
<?php if ($error !== ''): ?>
    <div class="msg err"><?= h($error) ?></div>
<?php endif; ?>

<section class="card">
    <h2 style="margin-top:0;font-size:1.1rem;">Browse master components</h2>
    <p class="meta">Search the imported compliance / master component database (~70k parts).</p>
    <a class="btn" href="components.php">Open Master Components</a>
</section>

<section class="card">
    <h2 style="margin-top:0;font-size:1.1rem;">Add part lookup note</h2>
    <form method="post" action="index.php">
        <label for="part_number">Part number</label>
        <input id="part_number" name="part_number" placeholder="e.g. ATmega328P" required>

        <label for="manufacturer">Manufacturer (optional)</label>
        <input id="manufacturer" name="manufacturer" placeholder="e.g. Microchip">

        <label for="notes">Notes (optional)</label>
        <textarea id="notes" name="notes" rows="3" placeholder="Any notes about this part"></textarea>

        <button type="submit">Save to SQLite</button>
    </form>
</section>

<section class="card">
    <h2 style="margin-top:0;font-size:1.1rem;">Recent notes</h2>
    <?php if (!$rows): ?>
        <p class="meta">No rows yet. Add one above.</p>
    <?php else: ?>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>Part</th>
                        <th>Manufacturer</th>
                        <th>Notes</th>
                        <th>Created</th>
                    </tr>
                </thead>
                <tbody>
                <?php foreach ($rows as $row): ?>
                    <tr>
                        <td><?= h($row['part_number']) ?></td>
                        <td><?= h($row['manufacturer'] ?: '—') ?></td>
                        <td><?= h($row['notes'] ?: '—') ?></td>
                        <td class="meta"><?= h($row['created_at']) ?></td>
                    </tr>
                <?php endforeach; ?>
                </tbody>
            </table>
        </div>
    <?php endif; ?>
</section>

<?php render_footer(); ?>
