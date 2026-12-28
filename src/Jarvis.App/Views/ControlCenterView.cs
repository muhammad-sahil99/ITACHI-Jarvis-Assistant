using System.Text.Json;
using Jarvis.App.Ui;
using Jarvis.Core.Agents;
using Jarvis.Core.Bridge;

namespace Jarvis.App.Views;

/// <summary>
/// F4: the Control Center. It lists the panels the AI can open, shows and edits role
/// permissions (every change needs its own approval card) and reports what sandbox
/// tools this machine has. It never pretends Docker, WSL or a worker session exist.
/// </summary>
internal sealed class ControlCenterView : UserControl
{
    private readonly AppRuntime _runtime;
    private readonly Action<string, string> _log;
    private readonly Action<string> _status;
    private readonly Action<string> _openView;
    private readonly ListBox _viewList = new();
    private readonly Label _viewNote = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 200, 36);
    private readonly DataGridView _grid = new();
    private readonly ComboBox _roleBox = new();
    private readonly TextBox _toolsBox = new();
    private readonly NumericUpDown _actions = new() { Minimum = 1, Maximum = 100, Value = 10, Width = 64 };
    private readonly NumericUpDown _seconds = new() { Minimum = 5, Maximum = 600, Value = 150, Width = 72 };
    private readonly NumericUpDown _tokens = new() { Minimum = 0, Maximum = 200000, Value = 0, Width = 84, Increment = 500 };
    private readonly Label _permNote = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 420, 36);
    private readonly Label _sandboxText = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 240, 300);
    private readonly GlowButton _apply;
    private readonly GlowButton _reset;
    private readonly GlowButton _open;
    private bool _busy;
    private bool _f4 => _runtime.Features.IsEnabled("F4");

    public ControlCenterView(AppRuntime runtime, Action<string, string> log, Action<string> status, Action<string> openView)
    {
        _runtime = runtime; _log = log; _status = status; _openView = openView;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 3, Margin = new Padding(0) };
        root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 22));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        header.Controls.Add(Theme.MakeLabel("CONTROL CENTER", Theme.Heading, Theme.Text, 2, 8, 190, 28));
        header.Controls.Add(Theme.MakeLabel("Panels the AI can open, role permissions with their own approval, and an honest sandbox report.", Theme.Small, Theme.Muted, 200, 15, 560, 20));
        var switchNote = Theme.MakeLabel("The F4 switch is off. Turn it on in features.json to use the Control Center.", Theme.Small, Theme.Amber, 2, 0, 700, 20);

        var columns = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 3, RowCount = 1, Margin = new Padding(0) };
        columns.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 226));
        columns.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        columns.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 264));
        columns.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        // Left: panels the AI can open.
        var viewsCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0, 0, 8, 0) };
        viewsCard.Controls.Add(Theme.MakeLabel("OPEN A PANEL", Theme.SmallBold, Theme.Cyan, 0, 0, 200, 18));
        _viewList.Dock = DockStyle.Fill;
        _viewList.BackColor = Theme.PanelAlt;
        _viewList.ForeColor = Theme.Text;
        _viewList.BorderStyle = BorderStyle.None;
        _viewList.Font = Theme.Base;
        _viewList.IntegralHeight = false;
        _viewList.DoubleClick += async (_, _) => await OpenSelectedAsync();
        _viewNote.Dock = DockStyle.Bottom;
        _open = new GlowButton("OPEN", ButtonKind.Primary, 96) { Dock = DockStyle.Bottom, Margin = new Padding(0, 6, 0, 6) };
        _open.Click += async (_, _) => await OpenSelectedAsync();
        var viewsHost = new Panel { Dock = DockStyle.Fill };
        viewsHost.Controls.Add(_viewList);
        var viewsBottom = new Panel { Dock = DockStyle.Bottom, Height = 56, BackColor = Theme.Panel };
        _viewNote.Dock = DockStyle.Top;
        _viewNote.Height = 34;
        _viewNote.Location = new Point(0, 2);
        _open.Dock = DockStyle.None;
        _open.Location = new Point(0, 30);
        _open.Width = 100;
        viewsBottom.Controls.Add(_viewNote);
        viewsBottom.Controls.Add(_open);
        viewsCard.Controls.Add(viewsHost);
        viewsCard.Controls.Add(viewsBottom);
        viewsHost.BringToFront();

        // Middle: role permissions with approval for changes.
        var permCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0, 0, 8, 0) };
        permCard.Controls.Add(Theme.MakeLabel("ROLE PERMISSIONS", Theme.SmallBold, Theme.Cyan, 0, 0, 260, 18));
        Theme.StyleGrid(_grid);
        _grid.Columns.Add(Theme.Column("role", "Role", 22, 70));
        _grid.Columns.Add(Theme.Column("tools", "Allowed tools", 62, 120));
        _grid.Columns.Add(Theme.Column("actions", "Actions", 8, 40));
        _grid.Columns.Add(Theme.Column("seconds", "Seconds", 8, 40));
        _grid.Columns.Add(Theme.Column("tokens", "Tokens", 8, 40));
        _grid.SelectionChanged += (_, _) => { if (_grid.CurrentRow is not null) LoadEditor(); };
        _grid.CellClick += (_, _) => LoadEditor();

        var editor = new Panel { Dock = DockStyle.Bottom, Height = 176, BackColor = Theme.Panel };
        editor.Controls.Add(Theme.MakeLabel("EDIT ROLE", Theme.SmallBold, Theme.Muted, 0, 4, 200, 16));
        _roleBox.DropDownStyle = ComboBoxStyle.DropDownList;
        _roleBox.Font = Theme.Base;
        _roleBox.BackColor = Theme.PanelAlt;
        _roleBox.ForeColor = Theme.Text;
        _roleBox.Location = new Point(0, 22);
        _roleBox.Width = 140;
        foreach (var role in AgentRoster.Roles) _roleBox.Items.Add(role);
        _roleBox.SelectedIndexChanged += (_, _) => FillFromRole();
        editor.Controls.Add(_roleBox);
        editor.Controls.Add(Theme.MakeLabel("Actions", Theme.Small, Theme.Muted, 150, 8, 60, 14));
        _actions.Location = new Point(150, 24);
        _actions.BackColor = Theme.PanelAlt;
        _actions.ForeColor = Theme.Text;
        editor.Controls.Add(_actions);
        editor.Controls.Add(Theme.MakeLabel("Seconds", Theme.Small, Theme.Muted, 222, 8, 60, 14));
        _seconds.Location = new Point(222, 24);
        _seconds.BackColor = Theme.PanelAlt;
        _seconds.ForeColor = Theme.Text;
        editor.Controls.Add(_seconds);
        editor.Controls.Add(Theme.MakeLabel("Tokens (0 = no limit)", Theme.Small, Theme.Muted, 302, 8, 130, 14));
        _tokens.Location = new Point(302, 24);
        _tokens.BackColor = Theme.PanelAlt;
        _tokens.ForeColor = Theme.Text;
        editor.Controls.Add(_tokens);
        editor.Controls.Add(Theme.MakeLabel("Allowed tools (comma separated, e.g. browser.*, file.read, web.*)", Theme.Small, Theme.Muted, 0, 50, 480, 16));
        _toolsBox.Location = new Point(0, 68);
        _toolsBox.Size = new Size(460, 24);
        _toolsBox.BackColor = Theme.PanelAlt;
        _toolsBox.ForeColor = Theme.Text;
        _toolsBox.BorderStyle = BorderStyle.FixedSingle;
        _toolsBox.Font = Theme.Mono;
        editor.Controls.Add(_toolsBox);
        _apply = new GlowButton("APPLY CHANGE", ButtonKind.Primary, 150) { Location = new Point(0, 100) };
        _reset = new GlowButton("RESET TO DEFAULT", ButtonKind.Secondary, 160) { Location = new Point(158, 100) };
        _apply.Click += async (_, _) => await ApplyAsync(false);
        _reset.Click += async (_, _) => await ApplyAsync(true);
        editor.Controls.Add(_apply);
        editor.Controls.Add(_reset);
        _permNote.Location = new Point(0, 138);
        _permNote.Size = new Size(460, 34);
        editor.Controls.Add(_permNote);

        var gridHost = new Panel { Dock = DockStyle.Fill, Padding = new Padding(0, 22, 0, 0) };
        gridHost.Controls.Add(_grid);
        permCard.Controls.Add(gridHost);
        permCard.Controls.Add(editor);

        // Right: honest sandbox report.
        var sandboxCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0) };
        sandboxCard.Controls.Add(Theme.MakeLabel("SANDBOX", Theme.SmallBold, Theme.Cyan, 0, 0, 200, 18));
        _sandboxText.Dock = DockStyle.Fill;
        _sandboxText.AutoSize = false;
        _sandboxText.Font = Theme.Small;
        _sandboxText.Padding = new Padding(0, 22, 0, 0);
        sandboxCard.Controls.Add(_sandboxText);

        columns.Controls.Add(viewsCard, 0, 0);
        columns.Controls.Add(permCard, 1, 0);
        columns.Controls.Add(sandboxCard, 2, 0);
        root.Controls.Add(header, 0, 0);
        root.Controls.Add(switchNote, 0, 1);
        root.Controls.Add(columns, 0, 2);
        Controls.Add(root);

        _switchNote = switchNote;
        RefreshEnabled();
    }

    private readonly Label _switchNote;

    private void RefreshEnabled()
    {
        bool on = _f4;
        _switchNote.Visible = !on;
        _viewList.Enabled = on;
        _open.Enabled = on;
        _grid.Enabled = on;
        _apply.Enabled = on;
        _reset.Enabled = on;
        _roleBox.Enabled = on;
        _toolsBox.Enabled = on;
        _actions.Enabled = on;
        _seconds.Enabled = on;
        _tokens.Enabled = on;
    }

    public async Task RefreshAsync()
    {
        if (IsDisposed) return;
        RefreshEnabled();
        if (!_f4) return;
        await LoadViewsAsync().ConfigureAwait(true);
        await LoadSandboxAsync().ConfigureAwait(true);
        LoadPermissions();
        if (_roleBox.SelectedIndex < 0 && _roleBox.Items.Count > 0) _roleBox.SelectedIndex = 0;
        FillFromRole();
    }

    private async Task LoadViewsAsync()
    {
        try
        {
            var data = await _runtime.Bridge.CallAsync("ui.views", null, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            _viewList.Items.Clear();
            if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("views", out var views) && views.ValueKind == JsonValueKind.Array)
            {
                foreach (var v in views.EnumerateArray())
                {
                    if (v.ValueKind != JsonValueKind.Object) continue;
                    string id = Str(v, "id");
                    string title = Str(v, "title");
                    if (id.Length > 0) _viewList.Items.Add(new ViewItem(id, title));
                }
            }
            _viewNote.Text = _viewList.Items.Count > 0 ? "The AI can open these with ui.open." : "The sidecar returned no views.";
        }
        catch (Exception e)
        {
            _viewNote.Text = "Views could not be read: " + e.Message;
        }
    }

    private async Task LoadSandboxAsync()
    {
        try
        {
            var data = await _runtime.Bridge.CallAsync("sandbox.status", null, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            var lines = new List<string>();
            bool dockerCli = Bool(data, "docker", "cli");
            bool dockerDesktop = Bool(data, "docker", "desktop");
            bool wsl = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("wsl", out var w) && w.ValueKind == JsonValueKind.True;
            bool isolated = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("isolated_browser_profile", out var iso) && iso.ValueKind == JsonValueKind.True;
            bool worker = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("worker_session", out var ws) && ws.ValueKind == JsonValueKind.True;
            lines.Add((dockerCli || dockerDesktop ? "FOUND" : "MISSING") + "  Docker  (CLI " + (dockerCli ? "yes" : "no") + ", Desktop " + (dockerDesktop ? "yes" : "no") + ")");
            lines.Add((wsl ? "FOUND" : "MISSING") + "  WSL");
            lines.Add((isolated ? "FOUND" : "MISSING") + "  Isolated browser profile");
            lines.Add((worker ? "FOUND" : "NOT BUILT") + "  Separate Windows worker session");
            if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("warnings", out var warnings) && warnings.ValueKind == JsonValueKind.Array)
            {
                lines.Add("");
                lines.Add("NOTES");
                foreach (var item in warnings.EnumerateArray())
                    if (item.ValueKind == JsonValueKind.String) lines.Add("· " + item.GetString());
            }
            string note = Str(data, "note");
            if (note.Length > 0) { lines.Add(""); lines.Add(note); }
            _sandboxText.Text = string.Join("\r\n", lines);
        }
        catch (Exception e)
        {
            _sandboxText.Text = "Sandbox status could not be read: " + e.Message;
        }
    }

    private void LoadPermissions()
    {
        _grid.Rows.Clear();
        foreach (var role in AgentRoster.Roles)
        {
            var perms = _runtime.Permissions.EffectiveFor(role);
            string tools = perms.AllowedTools.Contains("*") ? "*" : string.Join(", ", perms.AllowedTools);
            _grid.Rows.Add(role, tools, perms.MaxActionsPerTurn, perms.MaxSecondsPerTurn, perms.MaxTokensPerTurn == 0 ? "none" : perms.MaxTokensPerTurn.ToString());
        }
    }

    private void LoadEditor()
    {
        if (_grid.CurrentRow is null || _grid.CurrentRow.Cells.Count == 0) return;
        string role = _grid.CurrentRow.Cells[0].Value?.ToString() ?? "";
        int index = _roleBox.Items.IndexOf(role);
        if (index >= 0 && _roleBox.SelectedIndex != index) _roleBox.SelectedIndex = index;
        FillFromRole();
    }

    private void FillFromRole()
    {
        string role = _roleBox.SelectedItem?.ToString() ?? "";
        if (role.Length == 0) return;
        var perms = _runtime.Permissions.EffectiveFor(role);
        _toolsBox.Text = string.Join(", ", perms.AllowedTools);
        _actions.Value = Math.Clamp(perms.MaxActionsPerTurn, (int)_actions.Minimum, (int)_actions.Maximum);
        _seconds.Value = Math.Clamp(perms.MaxSecondsPerTurn, (int)_seconds.Minimum, (int)_seconds.Maximum);
        _tokens.Value = Math.Clamp(perms.MaxTokensPerTurn, (int)_tokens.Minimum, (int)_tokens.Maximum);
        _permNote.Text = "";
    }

    private async Task ApplyAsync(bool reset)
    {
        if (_busy || !_f4) return;
        string role = _roleBox.SelectedItem?.ToString() ?? "";
        if (role.Length == 0) { _permNote.Text = "Pick a role first."; return; }
        AgentPermissions after;
        if (reset)
        {
            after = AgentRoster.PermissionsFor(role);
        }
        else
        {
            var tools = _toolsBox.Text.Split(new[] { ',', ';', '\n', '\r' }, StringSplitOptions.RemoveEmptyEntries)
                .Select(t => t.Trim().ToLowerInvariant()).Where(t => t.Length > 0).Distinct().ToList();
            if (tools.Count == 0) { _permNote.Text = "Give at least one tool pattern, such as browser.* or file.read."; return; }
            after = new AgentPermissions(tools, (int)_actions.Value, (int)_seconds.Value, (int)_tokens.Value);
        }
        _busy = true;
        _apply.Enabled = false;
        _reset.Enabled = false;
        _permNote.ForeColor = Theme.Cyan;
        _permNote.Text = "Waiting for your approval card above...";
        _status("Permission change waits for your approval.");
        try
        {
            // F4: a permission change is a separate security check. No UI answer means no change.
            bool ok = await PermissionGuard.ConfirmAsync(_runtime.Permissions, role, after, _runtime.Approvals, "Control Center");
            if (ok)
            {
                _permNote.ForeColor = Theme.Green;
                _permNote.Text = reset ? $"Role {role} is back to its default permissions." : $"Role {role} permissions were approved and saved.";
                _log("control", $"Permission change for {role} was approved and saved.");
                LoadPermissions();
                FillFromRole();
            }
            else
            {
                _permNote.ForeColor = Theme.Amber;
                _permNote.Text = "Refused. Nothing changed. The change needs your approval card.";
                _log("control", $"Permission change for {role} was refused. Nothing changed.");
            }
        }
        catch (PermissionError e)
        {
            _permNote.ForeColor = Theme.Red;
            _permNote.Text = e.Message;
        }
        catch (Exception e)
        {
            _permNote.ForeColor = Theme.Red;
            _permNote.Text = "The change failed: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed && _f4) { _apply.Enabled = true; _reset.Enabled = true; }
        }
    }

    private async Task OpenSelectedAsync()
    {
        if (!_f4 || _busy) return;
        if (_viewList.SelectedItem is not ViewItem item)
        {
            _viewNote.Text = "Pick a panel in the list first.";
            return;
        }
        try
        {
            var data = await _runtime.Bridge.CallAsync("ui.open", new Dictionary<string, object?> { ["view"] = item.Id }, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            string title = Str(data, "title");
            _log("control", "Opened panel " + (title.Length > 0 ? title : item.Id) + ".");
            _openView(item.Id);
        }
        catch (BridgeException e)
        {
            _viewNote.Text = "The panel did not open: " + e.Message;
        }
        catch (Exception e)
        {
            _viewNote.Text = "The panel did not open: " + e.Message;
        }
    }

    private sealed record ViewItem(string Id, string Title)
    {
        public override string ToString() => Title + "  (" + Id + ")";
    }

    private static string Str(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : "";

    private static bool Bool(JsonElement obj, string parent, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(parent, out var p) && p.ValueKind == JsonValueKind.Object
        && p.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.True;
}
