using Jarvis.App.Ui;
using Jarvis.Core.Bridge;
using Jarvis.Core.Business;

namespace Jarvis.App.Views;

/// <summary>
/// K7: business records. Shows the summary line, and one grid for leads, quotes,
/// invoices or orders, or for the leads that are due for a follow-up. Records are
/// read from business.json; the only change the screen makes is a confirmed delete.
/// </summary>
internal sealed class BusinessView : UserControl
{
    private sealed record KindOption(string Label, string Kind, bool FollowUps)
    {
        public override string ToString() => Label;
    }

    private static readonly KindOption[] Kinds =
    {
        new("Leads", "leads", false),
        new("Quotes", "quotes", false),
        new("Invoices", "invoices", false),
        new("Orders", "orders", false),
        new("Follow-ups due", "leads", true),
    };

    private const string InfoNote = "Business records stay in business.json on this machine. Totals come from line items; no payment is taken and no document is sent.";

    private readonly AppRuntime _runtime;
    private readonly Action<string, string> _log;
    private readonly Action<string> _status;
    private readonly DataGridView _grid = new();
    private readonly ComboBox _kindBox = new();
    private readonly Label _summary = Theme.MakeLabel("Business summary", Theme.Base, Theme.Text, 0, 0, 600, 24);
    private readonly Label _note = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 600, 20);
    private readonly GlowButton _refresh;
    private readonly GlowButton _delete;
    private bool _busy;
    private bool _k7 => _runtime.Features.IsEnabled("K7");

    public BusinessView(AppRuntime runtime, Action<string, string> log, Action<string> status)
    {
        _runtime = runtime; _log = log; _status = status;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 5, Margin = new Padding(0) };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 28));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 36));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 26));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        var title = Theme.MakeLabel("BUSINESS", Theme.Heading, Theme.Text, 2, 8, 130, 28);
        var sub = Theme.MakeLabel("Leads, quotes, invoices and orders kept on this machine, with the leads that are due for a follow-up.", Theme.Small, Theme.Muted, 136, 15, 560, 20);
        _refresh = new GlowButton("REFRESH", ButtonKind.Ghost, 86) { Anchor = AnchorStyles.Top | AnchorStyles.Right };
        _refresh.Click += async (_, _) => await RefreshAsync();
        header.Controls.AddRange(new Control[] { title, sub, _refresh });
        header.Resize += (_, _) => { _refresh.Location = new Point(Math.Max(0, header.ClientSize.Width - _refresh.Width), 7); sub.Width = Math.Max(80, _refresh.Left - sub.Left - 8); };

        _summary.Dock = DockStyle.Fill;
        _summary.TextAlign = ContentAlignment.MiddleLeft;
        _summary.Margin = new Padding(0);

        var filter = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        filter.Controls.Add(Theme.MakeLabel("SHOW", Theme.SmallBold, Theme.Muted, 2, 9, 46, 18));
        _kindBox.DropDownStyle = ComboBoxStyle.DropDownList;
        _kindBox.Font = Theme.Base;
        _kindBox.BackColor = Theme.PanelAlt;
        _kindBox.ForeColor = Theme.Text;
        _kindBox.Location = new Point(52, 5);
        _kindBox.Width = 170;
        foreach (var option in Kinds) _kindBox.Items.Add(option);
        _kindBox.SelectedIndex = 0;
        _kindBox.SelectedIndexChanged += async (_, _) => await RefreshAsync();
        filter.Controls.Add(_kindBox);
        _delete = new GlowButton("DELETE SELECTED", ButtonKind.Danger, 150) { Location = new Point(234, 3) };
        _delete.Click += async (_, _) => await DeleteSelectedAsync();
        filter.Controls.Add(_delete);

        var card = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(6), Margin = new Padding(0, 0, 0, 4) };
        Theme.StyleGrid(_grid);
        _grid.Dock = DockStyle.Fill;
        _grid.Columns.AddRange(new DataGridViewColumn[]
        {
            Theme.Column("ref", "Ref", 45, 60), Theme.Column("title", "Name / customer", 95, 120), Theme.Column("state", "Status", 45, 65),
            Theme.Column("amount", "Amount (USD)", 50, 75), Theme.Column("date", "Date", 55, 75), Theme.Column("detail", "Contact / detail", 75, 100),
        });
        card.Controls.Add(_grid);

        _note.Dock = DockStyle.Fill;

        root.Controls.Add(header, 0, 0);
        root.Controls.Add(_summary, 0, 1);
        root.Controls.Add(filter, 0, 2);
        root.Controls.Add(card, 0, 3);
        root.Controls.Add(_note, 0, 4);
        Controls.Add(root);
        RefreshEnabled();
        _ = RefreshAsync();
    }

    private void RefreshEnabled()
    {
        bool on = _k7;
        _kindBox.Enabled = on;
        _delete.Enabled = on;
        _grid.Enabled = on;
    }

    public async Task RefreshAsync()
    {
        if (_busy || IsDisposed) return;
        _busy = true;
        try
        {
            RefreshEnabled();
            if (!_k7)
            {
                _grid.Rows.Clear();
                _summary.ForeColor = Theme.Amber;
                _summary.Text = "Business records are off. Turn on the K7 switch to use them.";
                _note.ForeColor = Theme.Muted;
                _note.Text = "";
                return;
            }
            await LoadSummaryAsync();
            await LoadRowsAsync();
        }
        finally { _busy = false; }
    }

    private async Task LoadSummaryAsync()
    {
        try
        {
            var summary = await _runtime.Business.SummaryAsync();
            _summary.ForeColor = Theme.Text;
            _summary.Text = "Business · " + summary.Line;
        }
        catch (BridgeException e)
        {
            _summary.ForeColor = Theme.Red;
            _summary.Text = $"Could not load the business summary [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _summary.ForeColor = Theme.Red;
            _summary.Text = "Could not load the business summary: " + e.Message;
        }
    }

    private async Task LoadRowsAsync()
    {
        _grid.Rows.Clear();
        var option = _kindBox.SelectedItem as KindOption ?? Kinds[0];
        try
        {
            if (option.FollowUps)
            {
                var due = await _runtime.Business.FollowUpsAsync();
                foreach (var item in due.FollowUps)
                {
                    int index = _grid.Rows.Add("—", item.Name, "follow-up", "—", item.NextFollowUp.Length > 0 ? item.NextFollowUp : "—", "due " + (due.On.Length > 0 ? due.On : "today"));
                    _grid.Rows[index].Tag = item.Id;
                    _grid.Rows[index].Cells["state"].Style.ForeColor = Theme.Amber;
                }
                _note.ForeColor = due.Count == 0 ? Theme.Muted : Theme.Dim;
                _note.Text = due.Count == 0 ? "No open leads are due for a follow-up today." : InfoNote;
                return;
            }
            var list = await _runtime.Business.ListAsync(option.Kind);
            foreach (var row in list.Records)
            {
                int index = _grid.Rows.Add(row.RefText, row.Title, row.State, row.AmountText, row.DateText, row.Detail);
                _grid.Rows[index].Tag = row.Id;
                _grid.Rows[index].Cells["state"].Style.ForeColor = StateColor(option.Kind, row.State);
            }
            _note.ForeColor = list.Count == 0 ? Theme.Muted : Theme.Dim;
            _note.Text = list.Count == 0 ? $"No {option.Label.ToLowerInvariant()} recorded yet. Add one with the business.save route or ask Chef." : InfoNote;
        }
        catch (BridgeException e)
        {
            _note.ForeColor = Theme.Red;
            _note.Text = $"Could not load {option.Label.ToLowerInvariant()} [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Red;
            _note.Text = $"Could not load {option.Label.ToLowerInvariant()}: {e.Message}";
        }
    }

    private static Color StateColor(string kind, string state)
    {
        string s = (state ?? "").ToLowerInvariant();
        return kind switch
        {
            "leads" => s == "won" ? Theme.Green : s == "lost" ? Theme.Red : Theme.Muted,
            "quotes" => s == "accepted" ? Theme.Green : s == "declined" ? Theme.Red : Theme.Muted,
            "invoices" => s == "paid" ? Theme.Green : s == "overdue" ? Theme.Red : Theme.Muted,
            "orders" => s == "delivered" ? Theme.Green : s == "cancelled" ? Theme.Red : Theme.Muted,
            _ => Theme.Muted,
        };
    }

    private async Task DeleteSelectedAsync()
    {
        if (_busy || !_k7) return;
        var option = _kindBox.SelectedItem as KindOption;
        if (option is null) return;
        if (option.FollowUps) { _note.ForeColor = Theme.Amber; _note.Text = "Pick Leads, Quotes, Invoices or Orders to delete a record."; return; }
        if (_grid.CurrentRow?.Tag is not string id || id.Length == 0) { _note.ForeColor = Theme.Amber; _note.Text = "Pick a row to delete first."; return; }
        string label = _grid.CurrentRow.Cells["title"].Value?.ToString() ?? id;
        var answer = MessageBox.Show(this, $"Delete this record?\n\n{label}\n\nIt is removed from business.json. This cannot be undone.", "Delete " + option.Label.ToLowerInvariant(), MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2);
        if (answer != DialogResult.Yes) return;
        _busy = true;
        _delete.Enabled = false;
        try
        {
            await _runtime.Business.DeleteAsync(option.Kind, id);
            _log("business", $"Deleted {option.Kind} record '{label}'.");
            _status("Business record deleted.");
            await LoadSummaryAsync();
            await LoadRowsAsync();
        }
        catch (BridgeException e)
        {
            _note.ForeColor = Theme.Red;
            _note.Text = $"Could not delete [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Red;
            _note.Text = "Could not delete: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed && _k7) _delete.Enabled = true;
        }
    }
}
