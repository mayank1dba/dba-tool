/**
 * Shared client-side CSV export helper.
 *
 * For views where the data is already in the browser (fetched for an
 * on-screen check/report), building the CSV here avoids a redundant round
 * trip — and for DB-backed checks, a redundant connection to the customer
 * server. Server-side CSV export (see log_manual's /api/export) is still
 * the right call when the data isn't already client-side.
 */
function dbaDownloadCsv(filename, rows) {
    const esc = (cell) => {
        if (cell === null || cell === undefined) return '';
        const s = String(cell);
        return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
    };
    const csv = rows.map(row => row.map(esc).join(',')).join('\r\n');
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
}
