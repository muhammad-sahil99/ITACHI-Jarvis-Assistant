using Jarvis.App.Ui;
using Jarvis.Core.Features;

namespace Jarvis.App.Views;

/// <summary>K1: a small command palette. Type to filter, Enter or double-click to run, Esc to close.</summary>
public sealed class CommandPalette : Form
{
    private readonly TextBox _query = new() { Dock = DockStyle.Top, BackColor = Theme.PanelAlt, ForeColor = Theme.Text, BorderStyle = BorderStyle.FixedSingle, Font = Theme.Base, PlaceholderText = "Type a command…" };
    private readonly ListBox _list = new() { Dock = DockStyle.Fill, BackColor = Theme.Panel, ForeColor = Theme.Text, BorderStyle = BorderStyle.None, Font = Theme.Base, IntegralHeight = false };
    private IReadOnlyList<PaletteCommand> _shown = Array.Empty<PaletteCommand>();
    public PaletteCommand? Chosen { get; private set; }

    public CommandPalette()
    {
        Text = "JARVIS — commands";
        BackColor = Theme.Bg;
        ForeColor = Theme.Text;
        FormBorderStyle = FormBorderStyle.FixedSingle;
        StartPosition = FormStartPosition.CenterParent;
        ShowInTaskbar = false;
        TopMost = true;
        MinimizeBox = false;
        MaximizeBox = false;
        KeyPreview = true;
        ClientSize = new Size(640, 420);
        Padding = new Padding(10);

        var title = Theme.MakeLabel("COMMAND PALETTE", Theme.SmallBold, Theme.Cyan, 0, 0, 300, 18);
        title.Dock = DockStyle.Top;
        var hint = Theme.MakeLabel("Ctrl+Shift+Space opens this from any JARVIS screen. Enter runs the first match; Esc closes.", Theme.Small, Theme.Dim, 0, 0, 600, 18);
        hint.Dock = DockStyle.Top;
        var top = new Panel { Dock = DockStyle.Top, Height = 62, BackColor = Theme.Bg };
        title.Location = new Point(0, 0);
        hint.Location = new Point(0, 18);
        _query.Location = new Point(0, 38);
        _query.Width = 610;
        _query.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        top.Controls.AddRange(new Control[] { title, hint, _query });

        _list.Dock = DockStyle.Fill;
        var wrap = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Panel, Padding = new Padding(8) };
        wrap.Controls.Add(_list);
        Controls.Add(wrap);
        Controls.Add(top);

        _query.TextChanged += (_, _) => Refresh_();
        _query.KeyDown += OnQueryKeyDown;
        _list.KeyDown += (_, e) =>
        {
            if (e.KeyCode == Keys.Enter) { e.SuppressKeyPress = true; AcceptChoice(); }
            else if (e.KeyCode == Keys.Escape) { e.SuppressKeyPress = true; Close(); }
        };
        _list.DoubleClick += (_, _) => AcceptChoice();
        KeyDown += (_, e) => { if (e.KeyCode == Keys.Escape) Close(); };
        Shown += (_, _) => _query.Focus();
        Refresh_();
    }

    private void Refresh_()
    {
        _shown = CommandCatalog.Filter(_query.Text, 12);
        _list.BeginUpdate();
        _list.Items.Clear();
        if (_shown.Count == 0) _list.Items.Add("No matching command");
        else foreach (var command in _shown) _list.Items.Add(command.Title + "   ·   " + command.Hint);
        _list.EndUpdate();
        if (_shown.Count > 0) _list.SelectedIndex = 0;
    }

    private void OnQueryKeyDown(object? sender, KeyEventArgs e)
    {
        if (e.KeyCode == Keys.Enter) { e.SuppressKeyPress = true; AcceptChoice(); }
        else if (e.KeyCode == Keys.Down && _shown.Count > 0) { e.SuppressKeyPress = true; _list.Focus(); if (_list.SelectedIndex < 0) _list.SelectedIndex = 0; }
        else if (e.KeyCode == Keys.Escape) { e.SuppressKeyPress = true; Close(); }
    }

    private void AcceptChoice()
    {
        int index = _list.SelectedIndex;
        if (index < 0 || index >= _shown.Count) return;
        Chosen = _shown[index];
        DialogResult = DialogResult.OK;
        Close();
    }
}
