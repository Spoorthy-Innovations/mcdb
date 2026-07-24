<?php
declare(strict_types=1);

/**
 * Shared layout helpers. Expects $pageTitle and optional $pageWide.
 */

function render_header(string $pageTitle, bool $wide = false): void
{
    $active = basename($_SERVER['PHP_SELF'] ?? 'index.php');
    ?>
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title><?= h($pageTitle) ?> — <?= h(APP_NAME) ?></title>
    <link rel="stylesheet" href="assets/app.css">
</head>
<body>
<header class="topbar">
    <div class="topbar-inner">
        <a class="brand" href="index.php"><?= h(APP_NAME) ?></a>
        <nav class="menu" aria-label="Main">
            <a class="<?= $active === 'index.php' ? 'active' : '' ?>" href="index.php">Home</a>
            <a class="<?= $active === 'components.php' ? 'active' : '' ?>" href="components.php">Master Components</a>
        </nav>
    </div>
</header>
<main class="<?= $wide ? 'wide' : '' ?>">
    <?php
}

function render_footer(): void
{
    ?>
</main>
</body>
</html>
    <?php
}
