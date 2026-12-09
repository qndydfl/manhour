(() => {
    const roster = document.getElementById("default-worker-names");
    const rosterWarning = document.getElementById("default-worker-warning");
    const duplicateList = document.getElementById("default-worker-duplicates");
    const retention = document.getElementById("taskmaster-retention-hours");
    const retentionWarning = document.getElementById("taskmaster-retention-warning");

    function updateRosterWarning() {
        const counts = new Map();
        for (const part of roster.value.replace(/\r/g, "").split(/[,\n]/)) {
            const name = part.trim();
            if (name) counts.set(name, (counts.get(name) || 0) + 1);
        }
        const duplicates = [...counts].filter(([, count]) => count > 1);
        rosterWarning.hidden = duplicates.length === 0;
        duplicateList.textContent = duplicates.map(([name, count]) => `${name} ×${count}`).join(", ");
    }

    function updateRetentionWarning() {
        retentionWarning.hidden = !(
            retention.validity.valid &&
            retention.valueAsNumber < Number(retention.dataset.savedValue)
        );
    }

    roster.addEventListener("input", updateRosterWarning);
    retention.addEventListener("input", updateRetentionWarning);
    window.addEventListener("pageshow", () => {
        updateRosterWarning();
        updateRetentionWarning();
    });
})();
