using System.Runtime.InteropServices;
using Jarvis.App.Ui;
using Jarvis.App.Views;
using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Bridge;

namespace Jarvis.App;

public sealed class MainForm : Form
{
    private const int WM_NCHITTEST = 0x0084;
    private const int WM_NCLBUTTONDOWN = 0x00A1;
    private const int HTCAPTION = 2, HTCLIENT = 1, HTLEFT = 10, HTRIGHT = 11, HTTOP = 12, HTTOPLEFT = 13, HTTOPRIGHT = 14, HTBOTTOM = 15, HTBOTTOMLEFT = 16, HTBOTTOMRIGHT = 17;

    private const int WM_HOTKEY = 0x0312;
    private const uint MOD_ALT = 0x0001, MOD_CONTROL = 0x0002, MOD_SHIFT = 0x0004;
    private const int STOP_HOTKEY_ID = 0x4A56;
    private const int PALETTE_HOTKEY_ID = 0x4A57;

    [DllImport("user32.dll")] private static extern bool ReleaseCapture();
    [DllImport("user32.dll")] private static extern IntPtr SendMessage(IntPtr hWnd, int msg, int wParam, IntPtr lParam);
    [DllImport("user32.dll")] private static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);
    [DllImport("user32.dll")] private static extern bool UnregisterHotKey(IntPtr hWnd, int id);

    private readonly AppRuntime _runtime;
    private readonly Dictionary<string, NavButton> _nav = new();
    private readonly Dictionary<string, Control> _views = new();
    private readonly ChatView _chat;
    private readonly AgentsView _agentsView;
    private readonly TeamsView _teamsView;
    private readonly UsageView _usageView;
    private readonly TerminalView _terminalView;
    private readonly MemoriesView _memoriesView;
    private readonly SkillsView _skillsView;
    private readonly ControlCenterView _controlView;
    private readonly HardwareView _hardwareView;
    private readonly BusinessView _businessView;
    private readonly ActivityView _activity;
    private readonly GlowButton _stopAllButton;
    private readonly SoundBank _sounds;
    private readonly VoiceController _voice;
    private HoloWindow? _holo;
    private bool _stopped;
    private readonly AgentRosterList _roster = new();
    private readonly TableLayoutPanel _centerLayout = new();
    private readonly Label _topStatus = Theme.MakeLabel("● CONNECTING", Theme.SmallBold, Theme.Amber);
    private readonly Label _statusLeft = Theme.MakeLabel("Ready", Theme.Small, Theme.Muted);
    private readonly Label _inUseLabel = Theme.MakeLabel("", Theme.SmallBold, Theme.Amber);
    private readonly Label _statusRight = Theme.MakeLabel("", Theme.Small, Theme.Dim);
    private readonly System.Windows.Forms.Timer _uiTimer = new() { Interval = 500 };
    private readonly Queue<ApprovalRequest> _approvalQueue = new();
    private readonly Label _approvalTitle = Theme.MakeLabel("", Theme.Bold, Theme.Text);
    private readonly Label _approvalMeta = Theme.MakeLabel("", Theme.Small, Theme.Muted);
    private readonly GlowButton _approveButton;
    private readonly GlowButton _denyButton;
    private ApprovalRequest? _currentApproval;
    private readonly Queue<UserPromptRequest> _promptQueue = new();
    private readonly Label _promptTitle = Theme.MakeLabel("", Theme.Bold, Theme.Text);
    private readonly Label _promptMeta = Theme.MakeLabel("", Theme.Small, Theme.Muted);
    private readonly TextBox _promptInput = new() { BackColor = Theme.PanelAlt, ForeColor = Theme.Text, BorderStyle = BorderStyle.FixedSingle, Font = Theme.Base, UseSystemPasswordChar = true, MaxLength = 32 };
    private readonly GlowButton _promptSendButton;
    private readonly GlowButton _promptCancelButton;
    private UserPromptRequest? _currentPrompt;
    private int _agentsDirty = 1;
    private bool _paletteOpen;
    private bool _phonePollBusy;
    private int _uiTicks;
    private string _section = "Chat";

    public MainForm(AppRuntime runtime)
    {
        _runtime = runtime;
        Text = "JARVIS — Desktop Cockpit";
        BackColor = Theme.Bg;
        ForeColor = Theme.Text;
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.CenterScreen;
        MinimumSize = new Size(1180, 740);
        Size = new Size(1440, 900);
        WindowState = FormWindowState.Maximized;
        DoubleBuffered = true;
        Padding = new Padding(0);

        _activity = new ActivityView(SetStatus);

        // Root shell: custom title bar, three-column body, status bar.
        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 3, Margin = new Padding(0), Padding = new Padding(0) };
        root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 54));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 28));

        // ---------- title bar ----------
        var top = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Panel, Margin = new Padding(0) };
        top.Paint += (_, e) =>
        {
            using var pen = new Pen(Theme.Line);
            e.Graphics.DrawLine(pen, 0, top.Height - 1, top.Width, top.Height - 1);
            using var accent = new SolidBrush(Theme.Cyan);
            e.Graphics.FillRectangle(accent, 0, top.Height - 2, 188, 2);
        };
        var brand = Theme.MakeLabel("J.A.R.V.I.S", Theme.MonoBold, Theme.Cyan, 20, 15, 130, 24);
        var slash = Theme.MakeLabel("//", Theme.Mono, Theme.Dim, 146, 18, 22, 20);
        var chip = Theme.MakeLabel("DESKTOP COCKPIT", Theme.SmallBold, Theme.Muted, 172, 18, 180, 20);
        _topStatus.Anchor = AnchorStyles.Top | AnchorStyles.Right;
        _topStatus.TextAlign = ContentAlignment.MiddleRight;
        _topStatus.AutoSize = false;
        _topStatus.Height = 22;
        _topStatus.Width = 310;

        var btnMin = WindowButton("—", false);
        var btnMax = WindowButton("▢", false);
        var btnClose = WindowButton("✕", true);
        btnMin.Click += (_, _) => WindowState = FormWindowState.Minimized;
        btnMax.Click += (_, _) => ToggleMaximize();
        btnClose.Click += (_, _) => Close();
        // A8: global instant stop. Ctrl+Alt+S works from any window while JARVIS runs.
        _stopAllButton = new GlowButton("STOP", ButtonKind.Danger, 88);
        _stopAllButton.Click += async (_, _) => await ToggleStopAsync();
        top.Controls.AddRange(new Control[] { brand, slash, chip, _topStatus, _stopAllButton, btnMin, btnMax, btnClose });
        top.Resize += (_, _) =>
        {
            btnClose.Location = new Point(top.Width - btnClose.Width, 0);
            btnMax.Location = new Point(btnClose.Left - btnMax.Width, 0);
            btnMin.Location = new Point(btnMax.Left - btnMin.Width, 0);
            int statusLeft = Math.Max(370, btnMin.Left - _topStatus.Width - 14);
            _topStatus.Location = new Point(statusLeft, 17);
            _stopAllButton.Location = new Point(Math.Max(280, statusLeft - _stopAllButton.Width - 10), 10);
        };
        foreach (var drag in new Control[] { top, brand, slash, chip, _topStatus }) EnableDrag(drag);

        // ---------- body ----------
        var body = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 3, RowCount = 1, Margin = new Padding(0), Padding = new Padding(0) };
        body.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 196));
        body.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        body.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 306));
        body.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        // Left rail.
        var railCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(8, 10, 8, 8), Margin = new Padding(10, 10, 8, 8), BackColor = Theme.Panel };
        var railTitle = Theme.MakeLabel("WORKSPACE", Theme.SmallBold, Theme.Dim, 10, 6, 150, 18);
        railCard.Controls.Add(railTitle);
        var sections = new (string Name, string Glyph)[]
        {
            ("Chat", "◆"), ("Agents", "●"), ("Teams", "◌"), ("Terminal", ">_"), ("Memory", "◈"), ("Skills", "⚙"), ("Connectors", "⇄"), ("Business", "▤"), ("Models", "◇"), ("Usage", "▦"), ("Activity", "≡"), ("Hardware", "▥"), ("Control", "◎"),
        };
        int y = 32;
        foreach (var (name, glyph) in sections)
        {
            var button = new NavButton(name, glyph) { Location = new Point(8, y), Width = 148, Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right };
            string section = name;
            button.Click += (_, _) => SelectSection(section);
            _nav[name] = button;
            railCard.Controls.Add(button);
            y += 46;
        }
        var railFooter = Theme.MakeLabel("v0.1.0 · local-first\r\nC# host + Python sidecar", Theme.Small, Theme.Dim, 10, 10, 150, 36);
        railFooter.Anchor = AnchorStyles.Left | AnchorStyles.Bottom;
        railCard.Controls.Add(railFooter);
        railCard.Resize += (_, _) =>
        {
            int w = Math.Max(100, railCard.ClientSize.Width - 16);
            foreach (var button in _nav.Values) button.Width = w;
            railFooter.Location = new Point(10, Math.Max(32 + sections.Length * 46 + 8, railCard.ClientSize.Height - 50));
        };

        // Center: approval strip + content.
        var centerWrap = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg, Padding = new Padding(8, 10, 8, 8), Margin = new Padding(0) };
        _centerLayout.Dock = DockStyle.Fill;
        _centerLayout.BackColor = Theme.Bg;
        _centerLayout.ColumnCount = 1;
        _centerLayout.RowCount = 3;
        _centerLayout.Margin = new Padding(0);
        _centerLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        _centerLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 0));
        _centerLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 0));
        _centerLayout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        var approvalWrap = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg, Padding = new Padding(0, 0, 0, 8), Visible = false };
        var approvalCard = new CardPanel { Dock = DockStyle.Fill, BackColor = Color.FromArgb(33, 27, 21), BorderColor = Theme.Amber, Padding = new Padding(14, 8, 12, 8), Radius = 10 };
        var approvalTag = Theme.MakeLabel("APPROVAL NEEDED", Theme.SmallBold, Theme.Amber, 0, 4, 160, 18);
        _approvalTitle.Location = new Point(0, 22);
        _approvalTitle.Size = new Size(600, 24);
        _approvalMeta.Location = new Point(0, 46);
        _approvalMeta.Size = new Size(600, 20);
        _approveButton = new GlowButton("APPROVE", ButtonKind.Primary, 106) { Anchor = AnchorStyles.Top | AnchorStyles.Right };
        _denyButton = new GlowButton("DENY", ButtonKind.Danger, 88) { Anchor = AnchorStyles.Top | AnchorStyles.Right };
        _approveButton.Click += (_, _) => ResolveApproval(true);
        _denyButton.Click += (_, _) => ResolveApproval(false);
        approvalCard.Controls.AddRange(new Control[] { approvalTag, _approvalTitle, _approvalMeta, _approveButton, _denyButton });
        approvalCard.Resize += (_, _) =>
        {
            _approveButton.Location = new Point(approvalCard.ClientSize.Width - 14 - _approveButton.Width, 26);
            _denyButton.Location = new Point(_approveButton.Left - 10 - _denyButton.Width, 26);
            int textWidth = Math.Max(160, _denyButton.Left - 24);
            _approvalTitle.Width = textWidth; _approvalMeta.Width = textWidth;
        };
        approvalCard.Paint += (_, e) =>
        {
            using var pen = new Pen(Theme.Amber, 3);
            e.Graphics.DrawLine(pen, 1, 14, 1, approvalCard.Height - 14);
        };
        approvalWrap.Controls.Add(approvalCard);

        // H5: a one-time code prompt. The code goes only to the sidecar's 2FA route.
        var promptWrap = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg, Padding = new Padding(0, 0, 0, 8), Visible = false };
        var promptCard = new CardPanel { Dock = DockStyle.Fill, BackColor = Color.FromArgb(16, 29, 42), BorderColor = Theme.Cyan, Padding = new Padding(14, 8, 12, 8), Radius = 10 };
        var promptTag = Theme.MakeLabel("ONE-TIME CODE", Theme.SmallBold, Theme.Cyan, 0, 4, 200, 18);
        _promptTitle.Location = new Point(0, 22);
        _promptTitle.Size = new Size(600, 24);
        _promptMeta.Location = new Point(0, 46);
        _promptMeta.Size = new Size(600, 20);
        _promptInput.Location = new Point(0, 72);
        _promptInput.Size = new Size(240, 26);
        _promptSendButton = new GlowButton("SUBMIT CODE", ButtonKind.Primary, 130) { Anchor = AnchorStyles.Top | AnchorStyles.Right };
        _promptCancelButton = new GlowButton("CANCEL", ButtonKind.Danger, 88) { Anchor = AnchorStyles.Top | AnchorStyles.Right };
        _promptSendButton.Click += (_, _) => ResolvePrompt(_promptInput.Text);
        _promptCancelButton.Click += (_, _) => ResolvePrompt(null);
        _promptInput.KeyDown += (_, e) =>
        {
            if (e.KeyCode != Keys.Enter) return;
            e.SuppressKeyPress = true;
            ResolvePrompt(_promptInput.Text);
        };
        promptCard.Controls.AddRange(new Control[] { promptTag, _promptTitle, _promptMeta, _promptInput, _promptSendButton, _promptCancelButton });
        promptCard.Resize += (_, _) =>
        {
            _promptSendButton.Location = new Point(promptCard.ClientSize.Width - 14 - _promptSendButton.Width, 68);
            _promptCancelButton.Location = new Point(_promptSendButton.Left - 10 - _promptCancelButton.Width, 68);
            int textWidth = Math.Max(160, _promptCancelButton.Left - 24);
            _promptTitle.Width = textWidth; _promptMeta.Width = textWidth;
        };
        promptCard.Paint += (_, e) =>
        {
            using var pen = new Pen(Theme.Cyan, 3);
            e.Graphics.DrawLine(pen, 1, 14, 1, promptCard.Height - 14);
        };
        promptWrap.Controls.Add(promptCard);

        var contentHost = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg, Margin = new Padding(0) };
        // F1/F2: voice playback, microphone recording and local HUD sound effects.
        _sounds = new SoundBank(_runtime);
        _voice = new VoiceController(_runtime, _sounds);
        _chat = new ChatView(_runtime, _activity.Add, SetStatus, _voice);
        _agentsView = new AgentsView(_runtime, _activity.Add, SetStatus);
        _teamsView = new TeamsView(_runtime, SetStatus);
        var connectorsView = new ConnectorsView(_runtime, _activity.Add, SetStatus);
        var modelsView = new ModelsView(_runtime, _activity.Add);
        _usageView = new UsageView(_runtime, SetStatus);
        _terminalView = new TerminalView(_runtime, text => _activity.Add("terminal", text), SetStatus);
        _memoriesView = new MemoriesView(_runtime, text => _activity.Add("memory", text), SetStatus);
        _skillsView = new SkillsView(_runtime, text => _activity.Add("skills", text), SetStatus);
        _controlView = new ControlCenterView(_runtime, _activity.Add, SetStatus, OpenPanel);
        _hardwareView = new HardwareView(_runtime, _activity.Add, SetStatus);
        _businessView = new BusinessView(_runtime, _activity.Add, SetStatus);
        foreach (var (name, view) in new (string, Control)[]
        {
            ("Chat", _chat), ("Agents", _agentsView), ("Teams", _teamsView), ("Terminal", _terminalView), ("Memory", _memoriesView), ("Skills", _skillsView),
            ("Connectors", connectorsView), ("Business", _businessView), ("Models", modelsView), ("Usage", _usageView), ("Activity", _activity), ("Hardware", _hardwareView), ("Control", _controlView),
        })
        {
            view.Dock = DockStyle.Fill;
            view.Visible = false;
            _views[name] = view;
            contentHost.Controls.Add(view);
        }
        _centerLayout.Controls.Add(approvalWrap, 0, 0);
        _centerLayout.Controls.Add(promptWrap, 0, 1);
        _centerLayout.Controls.Add(contentHost, 0, 2);
        centerWrap.Controls.Add(_centerLayout);

        // Right: live roster.
        var rail = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(8, 10, 8, 8), Margin = new Padding(0, 10, 10, 8), BackColor = Theme.Panel };
        var rosterHeader = new Panel { Dock = DockStyle.Top, Height = 46, BackColor = Theme.Panel };
        rosterHeader.Controls.Add(Theme.MakeLabel("AGENT ROSTER", Theme.SmallBold, Theme.Cyan, 4, 2, 200, 18));
        rosterHeader.Controls.Add(Theme.MakeLabel("live snapshot · ★ marks a team leader", Theme.Small, Theme.Dim, 4, 21, 260, 18));
        var rosterNote = new Panel { Dock = DockStyle.Bottom, Height = 52, BackColor = Theme.Panel };
        rosterNote.Controls.Add(Theme.MakeLabel("Chef can inspect any agent at any time.\r\nRisky actions wait for your approval.", Theme.Small, Theme.Dim, 4, 6, 270, 38));
        _roster.Dock = DockStyle.Fill;
        rail.Controls.Add(_roster);
        rail.Controls.Add(rosterHeader);
        rail.Controls.Add(rosterNote);
        _roster.BringToFront();

        body.Controls.Add(railCard, 0, 0);
        body.Controls.Add(centerWrap, 1, 0);
        body.Controls.Add(rail, 2, 0);

        // ---------- status bar ----------
        var status = new Panel { Dock = DockStyle.Fill, BackColor = Color.FromArgb(10, 17, 30), Margin = new Padding(0) };
        status.Paint += (_, e) => { using var pen = new Pen(Theme.Line); e.Graphics.DrawLine(pen, 0, 0, status.Width, 0); };
        _statusLeft.AutoSize = false;
        _statusLeft.Location = new Point(16, 5);
        _statusLeft.Size = new Size(530, 18);
        _statusLeft.Font = Theme.Small;
        // H6: shows when JARVIS is using the screen or the microphone.
        _inUseLabel.AutoSize = false;
        _inUseLabel.TextAlign = ContentAlignment.MiddleRight;
        _inUseLabel.Location = new Point(555, 5);
        _inUseLabel.Size = new Size(190, 18);
        _inUseLabel.Font = Theme.SmallBold;
        _statusRight.AutoSize = false;
        _statusRight.TextAlign = ContentAlignment.MiddleRight;
        _statusRight.Location = new Point(760, 5);
        _statusRight.Size = new Size(600, 18);
        _statusRight.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        status.Controls.AddRange(new Control[] { _statusLeft, _inUseLabel, _statusRight });
        _statusRight.Text = "home " + _runtime.Home;

        root.Controls.Add(top, 0, 0);
        root.Controls.Add(body, 0, 1);
        root.Controls.Add(status, 0, 2);
        Controls.Add(root);

        _runtime.Agents.UserFacing += OnUserFacing;
        _runtime.Agents.AgentUpdated += OnAgentUpdated;
        _runtime.Approvals.Requested += OnApprovalRequested;
        _runtime.Prompts.Requested += OnPromptRequested;
        _runtime.Bridge.Event += OnBridgeEvent;
        _runtime.Bridge.Stderr += OnBridgeStderr;
        _uiTimer.Tick += (_, _) => OnUiTimer();
        _uiTimer.Start();
        FormClosing += OnFormClosing;

        SelectSection("Chat");
        RefreshAgents(true);
        _activity.Add("system", "JARVIS desktop cockpit started. Python sidecar connected; protocol " + BridgeClient.ProtocolVersion + ".");
        _ = _sounds.LoadAsync();
        _ = _voice.RefreshAsync();
        _ = RefreshGuardAsync();
    }

    private static Button WindowButton(string glyph, bool close)
    {
        var button = new Button
        {
            Text = glyph, Width = 46, Height = 54, FlatStyle = FlatStyle.Flat, BackColor = Theme.Panel, ForeColor = Theme.Muted,
            Font = new Font("Segoe UI Symbol", 10f, FontStyle.Regular, GraphicsUnit.Point), TabStop = false, Cursor = Cursors.Hand, UseVisualStyleBackColor = false,
            FlatAppearance = { BorderSize = 0, MouseOverBackColor = close ? Color.FromArgb(170, 52, 64) : Theme.PanelAlt, MouseDownBackColor = close ? Color.FromArgb(196, 58, 70) : Theme.PanelHot },
        };
        return button;
    }

    private void EnableDrag(Control control)
    {
        control.MouseDown += (_, e) =>
        {
            if (e.Button != MouseButtons.Left) return;
            if (e.Clicks == 2) { ToggleMaximize(); return; }
            ReleaseCapture();
            SendMessage(Handle, WM_NCLBUTTONDOWN, HTCAPTION, IntPtr.Zero);
        };
    }

    private void ToggleMaximize() => WindowState = WindowState == FormWindowState.Maximized ? FormWindowState.Normal : FormWindowState.Maximized;

    private void SetStatus(string text)
    {
        if (IsDisposed) return;
        if (InvokeRequired) { BeginInvoke(new Action(() => SetStatus(text))); return; }
        _statusLeft.Text = text;
    }

    private void SelectSection(string section)
    {
        if (!_views.ContainsKey(section)) return;
        _section = section;
        _hardwareView.Deactivate();
        foreach (var pair in _nav) pair.Value.Active = pair.Key == section;
        foreach (var pair in _views) pair.Value.Visible = pair.Key == section;
        _views[section].BringToFront();
        if (section == "Agents") _agentsView.RefreshData(true);
        else if (section == "Teams") _teamsView.RefreshData(true);
        else if (section == "Usage") _ = _usageView.RefreshAsync();
        else if (section == "Business") _ = _businessView.RefreshAsync();
        else if (section == "Terminal") _ = _terminalView.RefreshAsync();
        else if (section == "Memory") _ = _memoriesView.RefreshAsync();
        else if (section == "Skills") _ = _skillsView.RefreshAsync();
        else if (section == "Control") _ = _controlView.RefreshAsync();
        else if (section == "Hardware") _ = _hardwareView.ActivateAsync();
        else if (section == "Chat") RefreshAgents(true);
    }

    /// <summary>F4: view id from ui.open mapped to the matching cockpit section.</summary>
    private void OpenPanel(string viewId)
    {
        string section = (viewId ?? "").Trim().ToLowerInvariant() switch
        {
            "chat" => "Chat", "agents" => "Agents", "teams" => "Teams", "terminal" => "Terminal",
            "memory" => "Memory", "skills" => "Skills", "connectors" => "Connectors", "models" => "Models",
            "usage" => "Usage", "activity" => "Activity", "permissions" => "Control", "sandbox" => "Control", "hardware" => "Hardware", "business" => "Business",
            _ => "",
        };
        if (section.Length > 0 && _views.ContainsKey(section))
        {
            SelectSection(section);
            SetStatus("Opened the " + section + " panel.");
        }
    }

    /// <summary>F3: open one holo explanation window; a new panel replaces the old one.</summary>
    private void ShowHolo(System.Text.Json.JsonElement panel)
    {
        if (!_runtime.Features.IsEnabled("F3")) return;
        try
        {
            _holo?.Close();
            var window = new HoloWindow(panel);
            window.FormClosed += (_, _) => { if (ReferenceEquals(_holo, window)) _holo = null; };
            _holo = window;
            window.Show(this);
            _activity.Add("holo", "Opened an explanation window: " + Theme.Clip(window.Text, 80));
        }
        catch (Exception e)
        {
            _activity.Add("holo", "The explanation window could not open: " + e.Message);
        }
        _sounds.Play("done");
    }

    // ---------- runtime events (background threads) ----------
    private void OnUserFacing(string text)
    {
        if (IsDisposed) return;
        try
        {
            BeginInvoke(new Action(() =>
            {
                if (IsDisposed) return;
                _chat.AddAssistantBroadcast(text);
                _activity.Add("chef", text);
                SetStatus("Chef posted an update.");
                _sounds.Play("done");
                if (_voice.AutoSpeak && _voice.Enabled) _ = SpeakBroadcastAsync(text);
            }));
        }
        catch { }
    }

    private void OnAgentUpdated(AgentSnapshot snapshot) => Interlocked.Exchange(ref _agentsDirty, 1);

    /// <summary>I2: a rule alert from the local hardware monitor goes to the activity log, the Chat notes and Chef's inbox.</summary>
    private void OnHardwareAlert(System.Text.Json.JsonElement data)
    {
        string message = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("message", out var m) && m.ValueKind == System.Text.Json.JsonValueKind.String ? m.GetString() ?? "" : "Hardware rule alert.";
        string severity = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("severity", out var sev) && sev.ValueKind == System.Text.Json.JsonValueKind.String ? (sev.GetString() ?? "warning").ToUpperInvariant() : "WARNING";
        _activity.Add("hardware", severity + ": " + message);
        _sounds.Play("alert");
        _chat.AddSystemNote("Hardware alert (" + severity + "): " + message);
        SetStatus("Hardware alert: " + message);
        if (_runtime.Features.IsEnabled("I2"))
        {
            try { _runtime.Agents.NotifyChef("hardware.alert", message); } catch { }
        }
    }

    /// <summary>K4: a due schedule or an event trigger. It goes to Activity, Chat and Chef's inbox.</summary>
    private void OnSchedulerDue(System.Text.Json.JsonElement data)
    {
        string kind = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("kind", out var k) && k.ValueKind == System.Text.Json.JsonValueKind.String ? k.GetString() ?? "schedule" : "schedule";
        string name = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("name", out var n) && n.ValueKind == System.Text.Json.JsonValueKind.String ? n.GetString() ?? "scheduled job" : "scheduled job";
        string prompt = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("prompt", out var p) && p.ValueKind == System.Text.Json.JsonValueKind.String ? p.GetString() ?? "" : "";
        if (prompt.Length == 0) return;
        _activity.Add("scheduler", "Due (" + kind + "): " + name);
        _sounds.Play("alert");
        _chat.AddSystemNote("Scheduled task: " + name);
        SetStatus("Scheduled task due: " + name);
        if (_runtime.Features.IsEnabled("K4"))
        {
            try { _runtime.Agents.NotifyChef("scheduler.due", "Scheduled task \"" + name + "\": " + prompt); } catch { }
        }
    }

    private async Task SpeakBroadcastAsync(string text)
    {
        string? error = await _voice.SpeakAsync(Theme.Clip(text, 1500));
        if (IsDisposed) return;
        if (error is not null)
        {
            _activity.Add("voice", "Voice reply failed: " + error);
            SetStatus("Voice reply failed. The text is in Chat.");
        }
    }

    private void OnApprovalRequested(ApprovalRequest request)
    {
        if (IsDisposed) return;
        try { BeginInvoke(new Action(() => EnqueueApproval(request))); } catch { }
    }

    private void OnPromptRequested(UserPromptRequest prompt)
    {
        if (IsDisposed) return;
        try { BeginInvoke(new Action(() => EnqueuePrompt(prompt))); } catch { }
    }

    private void OnBridgeEvent(string name, System.Text.Json.JsonElement data)
    {
        if (IsDisposed) return;
        try
        {
            string raw = data.ValueKind == System.Text.Json.JsonValueKind.Undefined ? "" : data.GetRawText();
            BeginInvoke(new Action(() =>
            {
                if (IsDisposed) return;
                _activity.Add("bridge", $"{name} {raw}");
                if (name == "holo.show") ShowHolo(data);
                else if (name == "ui.open" && data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("view", out var view))
                    OpenPanel(view.GetString() ?? "");
                else if (name == "hardware.alert") OnHardwareAlert(data);
                else if (name == "scheduler.due") OnSchedulerDue(data);
                else if (name == "guard.indicator") ApplyInUse(data);
                else if (name == "hardware.alert_cleared")
                {
                    string subject = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("subject", out var subj) && subj.ValueKind == System.Text.Json.JsonValueKind.String ? subj.GetString() ?? "hardware" : "hardware";
                    _activity.Add("hardware", "Cleared: " + subject);
                }
            }));
        }
        catch { }
    }

    private void OnBridgeStderr(string line)
    {
        if (IsDisposed || string.IsNullOrWhiteSpace(line)) return;
        try
        {
            bool problem = line.Contains("Traceback", StringComparison.OrdinalIgnoreCase) || line.Contains("Error", StringComparison.OrdinalIgnoreCase) || line.Contains("Exception", StringComparison.OrdinalIgnoreCase);
            if (!problem && !line.StartsWith("warning", StringComparison.OrdinalIgnoreCase)) return;
            BeginInvoke(new Action(() => _activity.Add(problem ? "error" : "sidecar", line)));
        }
        catch { }
    }

    // ---------- approvals ----------
    private void EnqueueApproval(ApprovalRequest request)
    {
        if (_currentApproval is not null && _currentApproval.Id == request.Id) return;
        if (_currentApproval is null && _approvalQueue.Count == 0) { ShowApproval(request); return; }
        _approvalQueue.Enqueue(request);
        UpdateApprovalBadge();
    }

    private void ShowApproval(ApprovalRequest request)
    {
        _currentApproval = request;
        _approvalTitle.Text = $"{request.Agent} wants to  {request.Method}  →  {request.Target}";
        _approvalMeta.Text = $"risk: {request.Risk.ToUpperInvariant()}   ·   {request.Summary}";
        _centerLayout.RowStyles[0].Height = 102;
        _centerLayout.Controls[0]!.Visible = true;
        _approveButton.Enabled = true;
        _denyButton.Enabled = true;
        _activity.Add("approval", $"Waiting for you: {request.Agent} → {request.Method} on {request.Target} (risk {request.Risk}).");
        _sounds.Play("alert");
        _statusLeft.Text = "Approval needed: " + request.Method;
        UpdateApprovalBadge();
        _approveButton.Focus();
    }

    private void ResolveApproval(bool approved)
    {
        var request = _currentApproval;
        if (request is null) return;
        _currentApproval = null;
        _runtime.Approvals.Resolve(request.Id, approved);
        _activity.Add("approval", $"{(approved ? "Approved" : "Denied")}: {request.Method} on {request.Target} for {request.Agent}.");
        _approveButton.Enabled = false;
        _denyButton.Enabled = false;
        if (_approvalQueue.Count > 0) ShowApproval(_approvalQueue.Dequeue());
        else
        {
            _centerLayout.Controls[0]!.Visible = false;
            _centerLayout.RowStyles[0].Height = 0;
            SetStatus(approved ? "Approved. The agent is continuing." : "Denied. The agent will stop that action and report honestly.");
            UpdateApprovalBadge();
        }
    }

    private void UpdateApprovalBadge() => UpdateBadges();

    private void UpdateBadges()
    {
        int approvals = _approvalQueue.Count + (_currentApproval is null ? 0 : 1);
        int prompts = _promptQueue.Count + (_currentPrompt is null ? 0 : 1);
        if (approvals > 0)
        {
            _topStatus.Text = $"● APPROVAL NEEDED ({approvals})";
            _topStatus.ForeColor = Theme.Amber;
        }
        else if (prompts > 0)
        {
            _topStatus.Text = $"● CODE NEEDED ({prompts})";
            _topStatus.ForeColor = Theme.Cyan;
        }
    }

    // ---------- one-time code prompts (H5) ----------
    private void EnqueuePrompt(UserPromptRequest prompt)
    {
        if (_currentPrompt is not null && _currentPrompt.Id == prompt.Id) return;
        if (_currentPrompt is null && _promptQueue.Count == 0) { ShowPrompt(prompt); return; }
        _promptQueue.Enqueue(prompt);
        UpdateBadges();
    }

    private void ShowPrompt(UserPromptRequest prompt)
    {
        _currentPrompt = prompt;
        _promptTitle.Text = $"{prompt.Agent} needs a one-time code  →  {prompt.Target}";
        _promptMeta.Text = prompt.Message;
        _promptInput.Text = "";
        _centerLayout.RowStyles[1].Height = 112;
        _centerLayout.Controls[1]!.Visible = true;
        _activity.Add("prompt", $"Waiting for you: one-time code for {prompt.Target} ({prompt.Agent}). The code is not logged.");
        _statusLeft.Text = "One-time code needed";
        UpdateBadges();
        _promptInput.Focus();
    }

    private void ResolvePrompt(string? answer)
    {
        var prompt = _currentPrompt;
        if (prompt is null) return;
        string? clean = string.IsNullOrWhiteSpace(answer) ? null : answer.Trim();
        _currentPrompt = null;
        _promptInput.Text = "";
        _runtime.Prompts.Resolve(prompt.Id, clean);
        _activity.Add("prompt", clean is null ? $"Code cancelled for {prompt.Target}." : $"Code given for {prompt.Target}. It is not saved or logged.");
        if (_promptQueue.Count > 0) ShowPrompt(_promptQueue.Dequeue());
        else
        {
            _centerLayout.Controls[1]!.Visible = false;
            _centerLayout.RowStyles[1].Height = 0;
            SetStatus(clean is null ? "Code cancelled. The agent will report that it could not continue." : "Code sent to the page. The agent is continuing.");
            UpdateBadges();
        }
    }

    // ---------- periodic UI refresh ----------
    private void OnUiTimer()
    {
        if (IsDisposed) return;
        if (Interlocked.Exchange(ref _agentsDirty, 0) == 1) RefreshAgents(false);
        else if (_currentApproval is null && _approvalQueue.Count == 0 && _currentPrompt is null && _promptQueue.Count == 0 &&
                 (_topStatus.Text.StartsWith("● APPROVAL", StringComparison.Ordinal) || _topStatus.Text.StartsWith("● CODE", StringComparison.Ordinal))) RefreshAgents(true);
        // K10: every 5 seconds, collect notes left by the paired phone and give them to Chef.
        if (++_uiTicks >= 10) { _uiTicks = 0; if (!_phonePollBusy && _runtime.Features.IsEnabled("K10")) _ = PollPhoneInboxAsync(); }
    }

    private void RefreshAgents(bool force)
    {
        if (IsDisposed) return;
        IReadOnlyList<AgentSnapshot> agents;
        try { agents = _runtime.Agents.GetAgents(); } catch { return; }
        _roster.SetSnapshots(agents, force);
        _chat.UpdateCockpit(agents);
        if (_currentApproval is null && _approvalQueue.Count == 0 && _currentPrompt is null && _promptQueue.Count == 0)
        {
            bool active = agents.Any(a => a.IsBusy || a.State == "WaitingOnAgent");
            _topStatus.Text = active ? "● AGENTS ACTIVE" : "● PYTHON CONNECTED";
            _topStatus.ForeColor = active ? Theme.Amber : Theme.Green;
        }
        if (_section == "Agents") _agentsView.RefreshData();
        else if (_section == "Teams") _teamsView.RefreshData();
    }

    // ---------- window plumbing ----------
    protected override void OnHandleCreated(EventArgs e)
    {
        base.OnHandleCreated(e);
        try { RegisterHotKey(Handle, STOP_HOTKEY_ID, MOD_CONTROL | MOD_ALT, (uint)Keys.S); } catch { }
        // K1: Ctrl+Shift+Space opens the command palette while JARVIS runs.
        if (_runtime.Features.IsEnabled("K1"))
        {
            try { RegisterHotKey(Handle, PALETTE_HOTKEY_ID, MOD_CONTROL | MOD_SHIFT, (uint)Keys.Space); } catch { }
        }
    }

    protected override void OnHandleDestroyed(EventArgs e)
    {
        try { UnregisterHotKey(Handle, STOP_HOTKEY_ID); } catch { }
        try { UnregisterHotKey(Handle, PALETTE_HOTKEY_ID); } catch { }
        base.OnHandleDestroyed(e);
    }

    // ---------- K1 command palette ----------
    private void OpenCommandPalette()
    {
        if (IsDisposed || _paletteOpen) return;
        if (!_runtime.Features.IsEnabled("K1"))
        {
            SetStatus("The command palette (K1) is switched off.");
            return;
        }
        _paletteOpen = true;
        try
        {
            using var palette = new CommandPalette();
            if (palette.ShowDialog(this) == DialogResult.OK && palette.Chosen is not null) RunPaletteCommand(palette.Chosen);
        }
        finally { _paletteOpen = false; }
    }

    private async void RunPaletteCommand(Jarvis.Core.Features.PaletteCommand command)
    {
        try
        {
            switch (command.Kind)
            {
                case Jarvis.Core.Features.PaletteActionKind.Navigate:
                    SelectSection(command.Argument);
                    SetStatus("Opened the " + command.Argument + " panel.");
                    break;
                case Jarvis.Core.Features.PaletteActionKind.Stop:
                    if (!_stopped) await StopNowAsync();
                    break;
                case Jarvis.Core.Features.PaletteActionKind.Resume:
                    if (_stopped) await ToggleStopAsync();
                    break;
                case Jarvis.Core.Features.PaletteActionKind.Briefing:
                    await ShowBriefingAsync(command.Argument);
                    break;
                case Jarvis.Core.Features.PaletteActionKind.HealthScan:
                    await ShowHealthScanAsync();
                    break;
                case Jarvis.Core.Features.PaletteActionKind.PhoneStart:
                    await PhoneCompanionAsync(true);
                    break;
                case Jarvis.Core.Features.PaletteActionKind.PhoneStop:
                    await PhoneCompanionAsync(false);
                    break;
                case Jarvis.Core.Features.PaletteActionKind.LockSetup:
                    await SetupAppLockAsync();
                    break;
                case Jarvis.Core.Features.PaletteActionKind.LockDisable:
                    await DisableAppLockAsync();
                    break;
            }
        }
        catch (Exception e)
        {
            _activity.Add("error", command.Title + " failed: " + e.Message);
            SetStatus(command.Title + " failed: " + e.Message);
        }
    }

    private async Task ShowBriefingAsync(string kind)
    {
        if (!_runtime.Features.IsEnabled("K5"))
        {
            _chat.AddSystemNote("The briefing (K5) is switched off.");
            return;
        }
        var data = await _runtime.Bridge.CallAsync("briefing.get", new Dictionary<string, object?> { ["kind"] = kind }, TimeSpan.FromSeconds(30));
        string title = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("title", out var t) && t.ValueKind == System.Text.Json.JsonValueKind.String ? t.GetString() ?? "Briefing" : "Briefing";
        string text = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("text", out var x) && x.ValueKind == System.Text.Json.JsonValueKind.String ? x.GetString() ?? "" : "";
        _chat.AddSystemNote(text.Length > 0 ? text : title);
        _activity.Add("briefing", title);
        SetStatus(title + " is in Chat.");
    }

    private async Task ShowHealthScanAsync()
    {
        if (!_runtime.Features.IsEnabled("K11"))
        {
            _chat.AddSystemNote("The self-health scan (K11) is switched off.");
            return;
        }
        var data = await _runtime.Bridge.CallAsync("health.scan", null, TimeSpan.FromSeconds(30));
        var lines = new List<string>();
        if (data.ValueKind == System.Text.Json.JsonValueKind.Object)
        {
            if (data.TryGetProperty("counts", out var counts) && counts.ValueKind == System.Text.Json.JsonValueKind.Object)
                lines.Add("Health scan: " + counts.GetRawText());
            if (data.TryGetProperty("fixes", out var fixes) && fixes.ValueKind == System.Text.Json.JsonValueKind.Array)
                foreach (var fix in fixes.EnumerateArray())
                    if (fix.ValueKind == System.Text.Json.JsonValueKind.Object && fix.TryGetProperty("proposal", out var p) && p.ValueKind == System.Text.Json.JsonValueKind.String)
                        lines.Add("- " + p.GetString());
            if (lines.Count <= 1) lines.Add("No fixes were proposed.");
        }
        _chat.AddSystemNote(string.Join("\r\n", lines));
        _activity.Add("health", "Self-health scan finished.");
        SetStatus("Self-health scan finished. Results are in Chat.");
    }

    // ---------- H6 in-use indicator, H7 app lock ----------
    private async Task RefreshGuardAsync()
    {
        if (IsDisposed || !_runtime.Features.IsEnabled("H6")) return;
        try
        {
            var data = await _runtime.Bridge.CallAsync("guard.status", null, TimeSpan.FromSeconds(5));
            if (data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("in_use", out var inUse)) ApplyInUse(inUse);
        }
        catch { /* guard status is optional; the label stays empty */ }
    }

    private void ApplyInUse(System.Text.Json.JsonElement inUse)
    {
        if (IsDisposed || inUse.ValueKind != System.Text.Json.JsonValueKind.Object) return;
        bool screen = inUse.TryGetProperty("screen", out var s) && s.ValueKind == System.Text.Json.JsonValueKind.True;
        bool mic = inUse.TryGetProperty("mic", out var m) && m.ValueKind == System.Text.Json.JsonValueKind.True;
        _inUseLabel.Text = screen && mic ? "● SCREEN + MIC IN USE" : screen ? "● SCREEN IN USE" : mic ? "● MIC IN USE" : "";
        _inUseLabel.ForeColor = screen ? Theme.Amber : Theme.Cyan;
    }

    private async Task SetupAppLockAsync()
    {
        if (!_runtime.Features.IsEnabled("H7"))
        {
            _chat.AddSystemNote("The app lock (H7) is switched off.");
            return;
        }
        string? password = LockDialog.AskNewPassword();
        if (password is null) return;
        var data = await _runtime.Bridge.CallAsync("lock.setup", new Dictionary<string, object?> { ["password"] = password }, TimeSpan.FromSeconds(30));
        string code = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("recovery_code", out var c) && c.ValueKind == System.Text.Json.JsonValueKind.String ? c.GetString() ?? "" : "";
        if (code.Length > 0)
            MessageBox.Show(this, "App lock is on.\r\n\r\nRecovery code (shown once, write it down):\r\n" + code + "\r\n\r\nIt is stored only as a hash and cannot be shown again.", "JARVIS — app lock", MessageBoxButtons.OK, MessageBoxIcon.Information);
        _chat.AddSystemNote("App lock is on. The recovery code was shown once; it is not saved in clear.");
        _activity.Add("lock", "App lock enabled.");
        SetStatus("App lock is on. JARVIS will ask for the password on the next start.");
    }

    private async Task DisableAppLockAsync()
    {
        if (!_runtime.Features.IsEnabled("H7"))
        {
            _chat.AddSystemNote("The app lock (H7) is switched off.");
            return;
        }
        string? password = LockDialog.AskPassword("Turn off app lock", "Enter your current password.");
        if (password is null) return;
        await _runtime.Bridge.CallAsync("lock.disable", new Dictionary<string, object?> { ["password"] = password }, TimeSpan.FromSeconds(30));
        _chat.AddSystemNote("App lock is off. The saved password and recovery code were removed.");
        _activity.Add("lock", "App lock disabled.");
        SetStatus("App lock is off.");
    }

    private async Task PhoneCompanionAsync(bool start)
    {
        if (!_runtime.Features.IsEnabled("K10"))
        {
            _chat.AddSystemNote("The phone companion (K10) is switched off.");
            return;
        }
        var parameters = start ? new Dictionary<string, object?> { ["port"] = 8765, ["expose_lan"] = true } : null;
        var data = await _runtime.Bridge.CallAsync(start ? "phone.start" : "phone.stop", parameters, TimeSpan.FromSeconds(15));
        string message;
        if (start)
        {
            string url = data.TryGetProperty("lan_url", out var u) && u.ValueKind == System.Text.Json.JsonValueKind.String && (u.GetString() ?? "").Length > 0 ? u.GetString()! : (data.TryGetProperty("url", out var lu) ? lu.GetString() ?? "" : "");
            string code = data.TryGetProperty("pairing_code", out var c) ? c.GetString() ?? "" : "";
            message = "Phone companion is on. Open " + url + " on your phone and enter the pairing code: " + code + ". Plain HTTP on your local network only.";
        }
        else message = "Phone companion is stopped.";
        _chat.AddSystemNote(message);
        _activity.Add("phone", message);
        SetStatus(start ? "Phone companion started." : "Phone companion stopped.");
    }

    private async Task PollPhoneInboxAsync()
    {
        if (_phonePollBusy || IsDisposed || !_runtime.Features.IsEnabled("K10")) return;
        _phonePollBusy = true;
        try
        {
            var data = await _runtime.Bridge.CallAsync("phone.inbox", null, TimeSpan.FromSeconds(5));
            if (data.ValueKind != System.Text.Json.JsonValueKind.Object || !data.TryGetProperty("notes", out var notes) || notes.ValueKind != System.Text.Json.JsonValueKind.Array) return;
            var ids = new List<string>();
            foreach (var note in notes.EnumerateArray())
            {
                if (note.ValueKind != System.Text.Json.JsonValueKind.Object) continue;
                string id = note.TryGetProperty("id", out var i) ? i.GetString() ?? "" : "";
                string text = note.TryGetProperty("text", out var tx) ? tx.GetString() ?? "" : "";
                if (id.Length > 0) ids.Add(id);
                if (text.Length == 0) continue;
                _activity.Add("phone", "Phone note: " + text);
                _chat.AddSystemNote("Phone note: " + text);
                _runtime.Agents.NotifyChef("phone.note", "Phone companion note from the user: " + text);
            }
            if (ids.Count > 0) await _runtime.Bridge.CallAsync("phone.ack", new Dictionary<string, object?> { ["ids"] = ids }, TimeSpan.FromSeconds(5));
        }
        catch { /* the companion may be stopped or the feature off */ }
        finally { _phonePollBusy = false; }
    }

    private async Task StopNowAsync()
    {
        bool ok = await _runtime.StopAllAsync();
        if (IsDisposed) return;
        if (!ok)
        {
            _activity.Add("stop", "STOP did not reach the sidecar.");
            SetStatus("STOP did not reach the sidecar.");
            return;
        }
        _stopped = true;
        _stopAllButton.Text = "RESUME";
        _activity.Add("stop", "STOP pressed. All control is halted.");
        SetStatus("STOPPED: all control is halted. Press RESUME to continue.");
    }

    private async Task ToggleStopAsync()
    {
        if (!_stopped) { await StopNowAsync(); return; }
        bool ok = await _runtime.ResumeAllAsync();
        if (IsDisposed || !ok) return;
        _stopped = false;
        _stopAllButton.Text = "STOP";
        _activity.Add("stop", "Control resumed.");
        SetStatus("Control resumed.");
    }

    protected override void WndProc(ref Message m)
    {
        base.WndProc(ref m);
        if (m.Msg == WM_HOTKEY && (int)m.WParam == STOP_HOTKEY_ID)
        {
            _ = StopNowAsync();
            return;
        }
        if (m.Msg == WM_HOTKEY && (int)m.WParam == PALETTE_HOTKEY_ID)
        {
            OpenCommandPalette();
            return;
        }
        if (m.Msg != WM_NCHITTEST || WindowState != FormWindowState.Normal || (int)m.Result != HTCLIENT) return;
        Point p = PointToClient(Cursor.Position);
        const int grip = 7;
        bool left = p.X <= grip, right = p.X >= ClientSize.Width - grip, top = p.Y <= grip, bottom = p.Y >= ClientSize.Height - grip;
        int hit = left && top ? HTTOPLEFT : right && top ? HTTOPRIGHT : left && bottom ? HTBOTTOMLEFT : right && bottom ? HTBOTTOMRIGHT
            : left ? HTLEFT : right ? HTRIGHT : top ? HTTOP : bottom ? HTBOTTOM : 0;
        if (hit != 0) m.Result = (IntPtr)hit;
    }

    private void OnFormClosing(object? sender, FormClosingEventArgs e)
    {
        _uiTimer.Stop();
        _voice.Interrupt();
        try { _holo?.Close(); } catch { }
        if (_currentApproval is not null) { _runtime.Approvals.Resolve(_currentApproval.Id, false); _currentApproval = null; }
        while (_approvalQueue.Count > 0) _runtime.Approvals.Resolve(_approvalQueue.Dequeue().Id, false);
        if (_currentPrompt is not null) { _runtime.Prompts.Resolve(_currentPrompt.Id, null); _currentPrompt = null; }
        while (_promptQueue.Count > 0) _runtime.Prompts.Resolve(_promptQueue.Dequeue().Id, null);
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            _uiTimer.Stop();
            _uiTimer.Dispose();
            _runtime.Agents.UserFacing -= OnUserFacing;
            _runtime.Agents.AgentUpdated -= OnAgentUpdated;
            _runtime.Approvals.Requested -= OnApprovalRequested;
            _runtime.Prompts.Requested -= OnPromptRequested;
            _runtime.Bridge.Event -= OnBridgeEvent;
            _runtime.Bridge.Stderr -= OnBridgeStderr;
        }
        base.Dispose(disposing);
    }
}
