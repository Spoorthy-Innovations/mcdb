<?php
declare(strict_types=1);

require __DIR__ . '/config.php';
require __DIR__ . '/layout.php';

const PAGE_SIZE_OPTIONS = [25, 50, 100, 200];
const SORTABLE = [
    'manufacturer_partnumber' => 'Part number',
    'manufacturer_name' => 'Manufacturer',
    'customer_name' => 'Customer',
    'lifecycle_status' => 'Lifecycle',
    'rohs3_status' => 'RoHS3',
    'id' => 'ID',
];

function qstr(string $key, string $default = ''): string
{
    return trim((string)($_GET[$key] ?? $default));
}

function qint(string $key, int $default): int
{
    $v = filter_input(INPUT_GET, $key, FILTER_VALIDATE_INT);
    return $v === null || $v === false ? $default : $v;
}

$filters = [
    'q' => qstr('q'),
    'part' => qstr('part'),
    'manufacturer' => qstr('manufacturer'),
    'customer' => qstr('customer'),
    'description' => qstr('description'),
    'lifecycle' => qstr('lifecycle'),
    'rohs3' => qstr('rohs3'),
    'reach' => qstr('reach'),
    'prop65' => qstr('prop65'),
    'tsca' => qstr('tsca'),
    'pfas' => qstr('pfas'),
    'nea' => qstr('nea'),
    'canada_pfas' => qstr('canada_pfas'),
    'stock' => qstr('stock'),
    'leadtime' => qstr('leadtime'),
];

$sort = qstr('sort', 'manufacturer_partnumber');
if (!isset(SORTABLE[$sort])) {
    $sort = 'manufacturer_partnumber';
}
$dir = strtoupper(qstr('dir', 'ASC')) === 'DESC' ? 'DESC' : 'ASC';
$page = max(1, qint('page', 1));
$perPage = qint('per_page', 50);
if (!in_array($perPage, PAGE_SIZE_OPTIONS, true)) {
    $perPage = 50;
}

$error = '';
$rows = [];
$total = 0;
$lifecycles = [];
$statusOptions = [];

try {
    $pdo = compliance_db();

    $lifecycles = $pdo->query(
        "SELECT DISTINCT lifecycle_status AS v
         FROM consolidated_compliance
         WHERE lifecycle_status IS NOT NULL AND TRIM(lifecycle_status) != ''
         ORDER BY lifecycle_status COLLATE NOCASE"
    )->fetchAll(PDO::FETCH_COLUMN);

    foreach (['rohs3_status', 'reach_svhc_status', 'ca_prop_65_status', 'tsca_status', 'pfas_status'] as $col) {
        $statusOptions[$col] = $pdo->query(
            "SELECT DISTINCT {$col} AS v
             FROM consolidated_compliance
             WHERE {$col} IS NOT NULL AND TRIM({$col}) != ''
             ORDER BY {$col} COLLATE NOCASE
             LIMIT 80"
        )->fetchAll(PDO::FETCH_COLUMN);
    }

    $where = [];
    $params = [];

    if ($filters['q'] !== '') {
        $where[] = '(manufacturer_partnumber LIKE :q
            OR manufacturer_name LIKE :q
            OR customer_name LIKE :q
            OR manufacturer_description LIKE :q
            OR lifecycle_status LIKE :q
            OR rohs3_status LIKE :q
            OR reach_svhc_status LIKE :q
            OR ca_prop_65_status LIKE :q
            OR tsca_status LIKE :q
            OR pfas_status LIKE :q
            OR singapore_nea_status LIKE :q
            OR canada_pfas_status LIKE :q)';
        $params[':q'] = '%' . $filters['q'] . '%';
    }

    $likeMap = [
        'part' => 'manufacturer_partnumber',
        'manufacturer' => 'manufacturer_name',
        'customer' => 'customer_name',
        'description' => 'manufacturer_description',
        'stock' => 'stock_position',
        'leadtime' => 'supply_leadtime',
        'nea' => 'singapore_nea_status',
        'canada_pfas' => 'canada_pfas_status',
    ];
    foreach ($likeMap as $key => $col) {
        if ($filters[$key] !== '') {
            $ph = ':' . $key;
            $where[] = "{$col} LIKE {$ph}";
            $params[$ph] = '%' . $filters[$key] . '%';
        }
    }

    $exactMap = [
        'lifecycle' => 'lifecycle_status',
        'rohs3' => 'rohs3_status',
        'reach' => 'reach_svhc_status',
        'prop65' => 'ca_prop_65_status',
        'tsca' => 'tsca_status',
        'pfas' => 'pfas_status',
    ];
    foreach ($exactMap as $key => $col) {
        if ($filters[$key] !== '') {
            $ph = ':' . $key;
            $where[] = "{$col} = {$ph}";
            $params[$ph] = $filters[$key];
        }
    }

    $sqlWhere = $where ? ('WHERE ' . implode(' AND ', $where)) : '';

    $countStmt = $pdo->prepare("SELECT COUNT(*) FROM consolidated_compliance {$sqlWhere}");
    $countStmt->execute($params);
    $total = (int)$countStmt->fetchColumn();

    $pages = max(1, (int)ceil($total / $perPage));
    if ($page > $pages) {
        $page = $pages;
    }
    $offset = ($page - 1) * $perPage;

    $sql = "SELECT
                id,
                customer_name,
                manufacturer_name,
                manufacturer_partnumber,
                manufacturer_description,
                lifecycle_status,
                stock_position,
                supply_leadtime,
                rohs3_status,
                reach_svhc_status,
                ca_prop_65_status,
                tsca_status,
                pfas_status,
                singapore_nea_status,
                canada_pfas_status
            FROM consolidated_compliance
            {$sqlWhere}
            ORDER BY {$sort} COLLATE NOCASE {$dir}, id ASC
            LIMIT :limit OFFSET :offset";

    $stmt = $pdo->prepare($sql);
    foreach ($params as $k => $v) {
        $stmt->bindValue($k, $v);
    }
    $stmt->bindValue(':limit', $perPage, PDO::PARAM_INT);
    $stmt->bindValue(':offset', $offset, PDO::PARAM_INT);
    $stmt->execute();
    $rows = $stmt->fetchAll();
} catch (Throwable $e) {
    $error = $e->getMessage();
    $pages = 1;
}

function build_query(array $overrides = []): string
{
    global $filters, $sort, $dir, $page, $perPage;
    $base = array_merge($filters, [
        'sort' => $sort,
        'dir' => $dir,
        'page' => $page,
        'per_page' => $perPage,
    ], $overrides);
    $base = array_filter($base, static fn($v) => $v !== '' && $v !== null);
    return 'components.php?' . http_build_query($base);
}

function sort_link(string $col, string $label): string
{
    global $sort, $dir;
    $nextDir = ($sort === $col && $dir === 'ASC') ? 'DESC' : 'ASC';
    $arrow = '';
    if ($sort === $col) {
        $arrow = $dir === 'ASC' ? ' ▲' : ' ▼';
    }
    $href = h(build_query(['sort' => $col, 'dir' => $nextDir, 'page' => 1]));
    return '<a href="' . $href . '">' . h($label . $arrow) . '</a>';
}

render_header('Master Components', true);
?>

<h1>Master Components</h1>
<p class="sub">Browse and search the consolidated compliance / master component catalog.</p>

<?php if ($error !== ''): ?>
    <div class="msg err"><?= h($error) ?></div>
<?php else: ?>

<div class="stats">
    <div class="stat"><strong><?= number_format($total) ?></strong> matching rows</div>
    <div class="stat">Page <strong><?= (int)$page ?></strong> / <?= (int)$pages ?></div>
    <div class="stat"><?= (int)$perPage ?> per page</div>
</div>

<section class="card">
    <h2 style="margin-top:0;font-size:1.1rem;">Search</h2>
    <form method="get" action="components.php">
        <div class="search-grid">
            <div class="full">
                <label for="q">Global search (any field)</label>
                <input id="q" name="q" value="<?= h($filters['q']) ?>" placeholder="e.g. ALL2647, RoHS, Oxford">
            </div>

            <div>
                <label for="part">Part number</label>
                <input id="part" name="part" value="<?= h($filters['part']) ?>" placeholder="Contains…">
            </div>
            <div>
                <label for="manufacturer">Manufacturer</label>
                <input id="manufacturer" name="manufacturer" value="<?= h($filters['manufacturer']) ?>" placeholder="Contains…">
            </div>
            <div>
                <label for="customer">Customer</label>
                <input id="customer" name="customer" value="<?= h($filters['customer']) ?>" placeholder="Contains…">
            </div>
            <div>
                <label for="description">Description</label>
                <input id="description" name="description" value="<?= h($filters['description']) ?>" placeholder="Contains…">
            </div>

            <div>
                <label for="lifecycle">Lifecycle</label>
                <select id="lifecycle" name="lifecycle">
                    <option value="">Any</option>
                    <?php foreach ($lifecycles as $v): ?>
                        <option value="<?= h($v) ?>" <?= $filters['lifecycle'] === $v ? 'selected' : '' ?>><?= h($v) ?></option>
                    <?php endforeach; ?>
                </select>
            </div>
            <div>
                <label for="rohs3">RoHS3</label>
                <select id="rohs3" name="rohs3">
                    <option value="">Any</option>
                    <?php foreach ($statusOptions['rohs3_status'] as $v): ?>
                        <option value="<?= h($v) ?>" <?= $filters['rohs3'] === $v ? 'selected' : '' ?>><?= h($v) ?></option>
                    <?php endforeach; ?>
                </select>
            </div>
            <div>
                <label for="reach">REACH SVHC</label>
                <select id="reach" name="reach">
                    <option value="">Any</option>
                    <?php foreach ($statusOptions['reach_svhc_status'] as $v): ?>
                        <option value="<?= h($v) ?>" <?= $filters['reach'] === $v ? 'selected' : '' ?>><?= h($v) ?></option>
                    <?php endforeach; ?>
                </select>
            </div>
            <div>
                <label for="prop65">CA Prop 65</label>
                <select id="prop65" name="prop65">
                    <option value="">Any</option>
                    <?php foreach ($statusOptions['ca_prop_65_status'] as $v): ?>
                        <option value="<?= h($v) ?>" <?= $filters['prop65'] === $v ? 'selected' : '' ?>><?= h($v) ?></option>
                    <?php endforeach; ?>
                </select>
            </div>
            <div>
                <label for="tsca">TSCA</label>
                <select id="tsca" name="tsca">
                    <option value="">Any</option>
                    <?php foreach ($statusOptions['tsca_status'] as $v): ?>
                        <option value="<?= h($v) ?>" <?= $filters['tsca'] === $v ? 'selected' : '' ?>><?= h($v) ?></option>
                    <?php endforeach; ?>
                </select>
            </div>
            <div>
                <label for="pfas">PFAS</label>
                <select id="pfas" name="pfas">
                    <option value="">Any</option>
                    <?php foreach ($statusOptions['pfas_status'] as $v): ?>
                        <option value="<?= h($v) ?>" <?= $filters['pfas'] === $v ? 'selected' : '' ?>><?= h($v) ?></option>
                    <?php endforeach; ?>
                </select>
            </div>

            <div>
                <label for="nea">Singapore NEA</label>
                <input id="nea" name="nea" value="<?= h($filters['nea']) ?>" placeholder="Contains…">
            </div>
            <div>
                <label for="canada_pfas">Canada PFAS</label>
                <input id="canada_pfas" name="canada_pfas" value="<?= h($filters['canada_pfas']) ?>" placeholder="Contains…">
            </div>
            <div>
                <label for="stock">Stock position</label>
                <input id="stock" name="stock" value="<?= h($filters['stock']) ?>" placeholder="Contains…">
            </div>
            <div>
                <label for="leadtime">Supply lead time</label>
                <input id="leadtime" name="leadtime" value="<?= h($filters['leadtime']) ?>" placeholder="Contains…">
            </div>

            <div>
                <label for="sort">Sort by</label>
                <select id="sort" name="sort">
                    <?php foreach (SORTABLE as $col => $label): ?>
                        <option value="<?= h($col) ?>" <?= $sort === $col ? 'selected' : '' ?>><?= h($label) ?></option>
                    <?php endforeach; ?>
                </select>
            </div>
            <div>
                <label for="dir">Direction</label>
                <select id="dir" name="dir">
                    <option value="ASC" <?= $dir === 'ASC' ? 'selected' : '' ?>>Ascending</option>
                    <option value="DESC" <?= $dir === 'DESC' ? 'selected' : '' ?>>Descending</option>
                </select>
            </div>
            <div>
                <label for="per_page">Rows per page</label>
                <select id="per_page" name="per_page">
                    <?php foreach (PAGE_SIZE_OPTIONS as $n): ?>
                        <option value="<?= $n ?>" <?= $perPage === $n ? 'selected' : '' ?>><?= $n ?></option>
                    <?php endforeach; ?>
                </select>
            </div>
        </div>

        <div class="btn-row" style="margin-top:1rem;">
            <button type="submit">Search</button>
            <a class="btn btn-secondary" href="components.php">Clear</a>
        </div>
    </form>
</section>

<section class="card">
    <h2 style="margin-top:0;font-size:1.1rem;">Results</h2>
    <?php if (!$rows): ?>
        <p class="meta">No matching components.</p>
    <?php else: ?>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th><?= sort_link('manufacturer_partnumber', 'Part #') ?></th>
                        <th><?= sort_link('manufacturer_name', 'Manufacturer') ?></th>
                        <th><?= sort_link('customer_name', 'Customer') ?></th>
                        <th>Description</th>
                        <th><?= sort_link('lifecycle_status', 'Lifecycle') ?></th>
                        <th>Stock</th>
                        <th>Lead time</th>
                        <th><?= sort_link('rohs3_status', 'RoHS3') ?></th>
                        <th>REACH</th>
                        <th>Prop65</th>
                        <th>TSCA</th>
                        <th>PFAS</th>
                        <th>SG NEA</th>
                        <th>CA PFAS</th>
                    </tr>
                </thead>
                <tbody>
                <?php foreach ($rows as $row): ?>
                    <tr>
                        <td><strong><?= h($row['manufacturer_partnumber'] ?? '') ?></strong></td>
                        <td><?= h($row['manufacturer_name'] ?? '') ?></td>
                        <td><?= h($row['customer_name'] ?? '') ?></td>
                        <td><?= h($row['manufacturer_description'] ?? '') ?></td>
                        <td><span class="badge"><?= h($row['lifecycle_status'] ?? '') ?></span></td>
                        <td><?= h($row['stock_position'] ?? '—') ?></td>
                        <td><?= h($row['supply_leadtime'] ?? '—') ?></td>
                        <td><?= h($row['rohs3_status'] ?? '') ?></td>
                        <td><?= h($row['reach_svhc_status'] ?? '') ?></td>
                        <td><?= h($row['ca_prop_65_status'] ?? '') ?></td>
                        <td><?= h($row['tsca_status'] ?? '') ?></td>
                        <td><?= h($row['pfas_status'] ?? '') ?></td>
                        <td><?= h($row['singapore_nea_status'] ?? '') ?></td>
                        <td><?= h($row['canada_pfas_status'] ?? '') ?></td>
                    </tr>
                <?php endforeach; ?>
                </tbody>
            </table>
        </div>

        <div class="pager">
            <div>
                <?php if ($page > 1): ?>
                    <a href="<?= h(build_query(['page' => $page - 1])) ?>">← Previous</a>
                <?php else: ?>
                    <span class="meta">← Previous</span>
                <?php endif; ?>
            </div>
            <div class="meta">Showing <?= number_format($offset + 1) ?>–<?= number_format($offset + count($rows)) ?> of <?= number_format($total) ?></div>
            <div>
                <?php if ($page < $pages): ?>
                    <a href="<?= h(build_query(['page' => $page + 1])) ?>">Next →</a>
                <?php else: ?>
                    <span class="meta">Next →</span>
                <?php endif; ?>
            </div>
        </div>
    <?php endif; ?>
</section>

<?php endif; ?>

<?php render_footer(); ?>
