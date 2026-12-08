(() => {
    const field = document.getElementById("login-team-field");
    const team = document.getElementById("login-team");
    const group = document.getElementById("login-workplace");
    if (!field || !team || !group) return;

    const groups = Array.from(group.options).filter((option) => option.value);
    const teams = Array.from(team.options).filter((option) => option.value);
    const initialGroup = group.value;
    team.value = group.selectedOptions[0]?.dataset.team ??
        (teams.length === 1 ? teams[0].value : "");

    function removePrompt(select) {
        if (select.value) select.querySelector('option[value=""]')?.remove();
    }

    function syncGroups(selection = "") {
        const prompt = new Option("그룹 선택", "");
        prompt.disabled = true;
        prompt.hidden = true;
        group.replaceChildren(prompt);
        groups.filter((option) => option.dataset.team === team.value)
            .forEach((option) => group.append(option));
        group.value = selection;
        if (group.selectedIndex < 0) group.value = "";
        group.disabled = !team.value;
        removePrompt(group);
    }

    field.hidden = false;
    team.disabled = false;
    team.required = true;
    removePrompt(team);
    syncGroups(initialGroup);
    team.addEventListener("change", () => {
        removePrompt(team);
        syncGroups();
    });
    group.addEventListener("change", () => removePrompt(group));
})();
