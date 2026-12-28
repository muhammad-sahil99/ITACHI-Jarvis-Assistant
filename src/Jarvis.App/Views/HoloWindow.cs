using System.Runtime.InteropServices;
using System.Text.Json;
using Jarvis.App.Ui;

namespace Jarvis.App.Views;

/// <summary>
/// F3: a holo explanation window opened by the AI (holo.show). It shows one title,
/// a short summary and numbered points. It reads only; no controls change anything.
/// </summary>
internal sealed class HoloWindow : Form
{
    private const int WM_NCLBUTTONDOWN = 0x00A1, HTCAPTION = 2;
    [DllImport("user32.dll")] private static extern bool ReleaseCapture();
    [DllImport("user32.dll")] private static extern IntPtr SendMessage(IntPtr hWnd, int msg, int wParam, IntPtr lParam);

    private readonly System.Windows.Forms.Timer _fade = new() { Interval = 20 };
    private readonly string _title;
    private readonly string _summary;
    private readonly string _kind;
    private readonly string _source;
    private readonly List<(string Label, string Text)> _points = new();
    private int _fadeStep;

    public HoloWindow(JsonElement panel)
    {
        _title = Str(panel, "title");
        _summary = Str(panel, "summary");
        _kind = Str(panel, "kind");
        _source = Str(panel, "source");
        if (panel.ValueKind == JsonValueKind.Object && panel.TryGetProperty("points", out var points) && points.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in points.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Object) continue;
                _points.Add((Str(item, "label"), Str(item, "text")));
            }
        }

        Text = "JARVIS — " + _title;
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.CenterParent;
        Size = new Size(600, 440);
        MinimumSize = new Size(420, 300);
        BackColor = Theme.Bg;
        Opacity = 0.0;
        DoubleBuffered = true;
        ShowInTaskbar = false;
        TopMost = false;
        Padding = new Padding(0);

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 3, Margin = new Padding(0), Padding = new Padding(0) };
        root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 92));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Panel };
        header.Paint += (_, e) =>
        {
            using var accent = new SolidBrush(Theme.Cyan);
            e.Graphics.FillRectangle(accent, 0, header.Height - 2, 150, 2);
            using var pen = new Pen(Theme.Line);
            e.Graphics.DrawLine(pen, 0, header.Height - 1, header.Width, header.Height - 1);
        };
        var tag = Theme.MakeLabel("HOLO EXPLANATION · " + _kind.ToUpperInvariant(), Theme.SmallBold, Theme.Cyan, 20, 12, 420, 18);
        var title = Theme.MakeLabel(_title, Theme.Heading, Theme.Text, 20, 32, 520, 32);
        var source = Theme.MakeLabel(_source.Length > 0 ? "from " + _source : "", Theme.Small, Theme.Dim, 20, 64, 420, 18);
        header.Controls.AddRange(new Control[] { tag, title, source });
        foreach (var drag in new Control[] { header, tag, title, source })
        {
            drag.MouseDown += (_, e) =>
            {
                if (e.Button != MouseButtons.Left) return;
                ReleaseCapture();
                SendMessage(Handle, WM_NCLBUTTONDOWN, HTCAPTION, IntPtr.Zero);
            };
        }

        var body = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg, AutoScroll = true, Padding = new Padding(20, 12, 20, 12) };
        var text = new RichTextBox
        {
            Dock = DockStyle.Fill, BorderStyle = BorderStyle.None, BackColor = Theme.Bg, ForeColor = Theme.Text,
            Font = Theme.Base, ReadOnly = true, DetectUrls = true, ScrollBars = RichTextBoxScrollBars.None, TabStop = false,
        };
        text.SelectionFont = Theme.Bold;
        text.SelectionColor = Theme.Text;
        text.AppendText(_summary + "\n\n");
        int index = 1;
        foreach (var (label, point) in _points)
        {
            text.SelectionFont = Theme.SmallBold;
            text.SelectionColor = Theme.Cyan;
            text.AppendText($"{index:00}  ");
            if (label.Length > 0)
            {
                text.SelectionFont = Theme.Bold;
                text.SelectionColor = Theme.Text;
                text.AppendText(label.ToUpperInvariant() + "\n     ");
            }
            text.SelectionFont = Theme.Base;
            text.SelectionColor = Theme.Text;
            text.AppendText((label.Length > 0 ? point : point) + "\n\n");
            index++;
        }
        body.Controls.Add(text);

        var footer = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Panel };
        var hint = Theme.MakeLabel("Opened by the AI. It shows text only. Drag the header to move it.", Theme.Small, Theme.Dim, 20, 14, 420, 18);
        var close = new GlowButton("CLOSE", ButtonKind.Secondary, 96) { Anchor = AnchorStyles.Top | AnchorStyles.Right };
        close.Click += (_, _) => Close();
        footer.Controls.AddRange(new Control[] { hint, close });
        footer.Resize += (_, _) => close.Location = new Point(footer.ClientSize.Width - close.Width - 16, 8);

        root.Controls.Add(header, 0, 0);
        root.Controls.Add(body, 0, 1);
        root.Controls.Add(footer, 0, 2);
        Controls.Add(root);

        KeyPreview = true;
        KeyDown += (_, e) => { if (e.KeyCode == Keys.Escape) Close(); };
        _fade.Tick += (_, _) =>
        {
            _fadeStep++;
            Opacity = Math.Min(0.94, _fadeStep * 0.09);
            if (_fadeStep >= 11) _fade.Stop();
        };
        Shown += (_, _) => _fade.Start();
        FormClosed += (_, _) => _fade.Dispose();
    }

    private static string Str(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : "";
}
