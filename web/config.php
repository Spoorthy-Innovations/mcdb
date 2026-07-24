<?php
declare(strict_types=1);

/**
 * Shared config for the PHP + SQLite web app.
 * Paths use __DIR__ so this works on Windows and Linux.
 */

define('APP_NAME', 'MCDB — Master Component DB');
define('DATA_DIR', __DIR__ . DIRECTORY_SEPARATOR . 'data');
define('DB_PATH', DATA_DIR . DIRECTORY_SEPARATOR . 'app.db');
// Compliance master DB lives one level up from web/ (project data/)
define('COMPLIANCE_DB_PATH', dirname(__DIR__) . DIRECTORY_SEPARATOR . 'data' . DIRECTORY_SEPARATOR . 'compliance.db');

if (!is_dir(DATA_DIR)) {
    mkdir(DATA_DIR, 0775, true);
}

function db(): PDO
{
    static $pdo = null;
    if ($pdo instanceof PDO) {
        return $pdo;
    }

    $pdo = new PDO('sqlite:' . DB_PATH, null, null, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
    ]);

    $pdo->exec(
        'CREATE TABLE IF NOT EXISTS lookups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            part_number TEXT NOT NULL,
            manufacturer TEXT NOT NULL DEFAULT \'\',
            notes TEXT NOT NULL DEFAULT \'\',
            created_at TEXT NOT NULL DEFAULT (datetime(\'now\'))
        )'
    );

    return $pdo;
}

function compliance_db(): PDO
{
    static $pdo = null;
    if ($pdo instanceof PDO) {
        return $pdo;
    }

    if (!is_file(COMPLIANCE_DB_PATH)) {
        throw new RuntimeException(
            'Compliance database not found at: ' . COMPLIANCE_DB_PATH
        );
    }

    $pdo = new PDO('sqlite:' . COMPLIANCE_DB_PATH, null, null, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
    ]);
    $pdo->exec('PRAGMA query_only = ON');

    return $pdo;
}

function h(?string $value): string
{
    return htmlspecialchars((string)$value, ENT_QUOTES, 'UTF-8');
}
