using Jarvis.App.Ui;
using Jarvis.Core.Bridge;
using Jarvis.Core.Business;

namespace Jarvis.App.Views;

/// <summary>
/// K7: business records. Shows the summary line and one list of leads, quotes,
/// invoices, orders or due follow-ups, with search. The editor below the grid
/// adds, changes and removes records in business.json, and gives each list one
/// quick step: advance a lead or an order, make an invoice from a quote, or mark
/// an invoice paid. The field rules, quick steps and search live in
/// <see cref="BusinessEditor"/> (Core) so tests can run them without WinForms.
/// No payment is taken and no document is sent.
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
    private readonly BusinessEditor _form = new();
    private readonly DataGridView _grid = new();
    private readonly ComboBox _kindBox = new();
    private readonly TextBox _search = new();
    private readonly Label _summary = Theme.MakeLabel("Business summary", Theme.Base, Theme.Text, 0, 0, 600, 24);
    private readonly Label _note = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 600, 20);
    private readonly GlowButton _refresh;
    private readonly Panel _editor = new();
    private readonly Label _editTitle = Theme.MakeLabel("", Theme.SmallBold, Theme.Cyan, 10, 6, 400, 16);
    private readonly Label _nameLabel = Theme.MakeLabel("Lead name", Theme.Small, Theme.Muted, 10, 24, 140, 14);
    private readonly TextBox _nameBox = new();
    private readonly Label _statusLabel = Theme.MakeLabel("Stage", Theme.Small, Theme.Muted, 282, 24, 90, 14);
    private readonly ComboBox _statusBox = new();
    private readonly Label _dateLabel = Theme.MakeLabel("Next follow-up (YYYY-MM-DD)", Theme.Small, Theme.Muted, 414, 24, 180, 14);
    private readonly TextBox _dateBox = new();
    private readonly Label _valueLabel = Theme.MakeLabel("Value (USD)", Theme.Small, Theme.Muted, 606, 24, 100, 14);
    private readonly TextBox _valueBox = new();
    private readonly Label _extraLabel = Theme.MakeLabel("Contact", Theme.Small, Theme.Muted, 10, 70, 160, 14);
    private readonly TextBox _extraBox = new();
    private readonly Label _sourceLabel = Theme.MakeLabel("Source", Theme.Small, Theme.Muted, 282, 70, 120, 14);
    private readonly TextBox _sourceBox = new();
    private readonly Label _linesLabel = Theme.MakeLabel("Notes", Theme.Small, Theme.Muted, 10, 116, 400, 14);
    private readonly TextBox _linesBox = new();
    private readonly GlowButton _save;
    private readonly GlowButton _new;
    private readonly GlowButton _action;
    private readonly GlowButton _delete;
    private readonly RowStyle _editorRow;

    private List<BusinessRecord> _records = new();
    private string _kind = "leads";
    private string _followUpDay = "";
    private bool _followUps;
    private bool _busy;
    private bool _rendering;
    private bool _suppressKindChange;
    private bool _k7 => _runtime.Features.IsEnabled("K7");

    public BusinessView(AppRuntime runtime, Action<string, string> log, Action<string> status)
    {
        _runtime = runtime; _log = log; _status = status;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 6, Margin = new Padding(0) };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 28));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 36));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        _editorRow = new RowStyle(SizeType.Absolute, 236);
        root.RowStyles.Add(_editorRow);
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 24));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        var title = Theme.MakeLabel("BUSINESS", Theme.Heading, Theme.Text, 2, 8, 130, 28);
        var sub = Theme.MakeLabel("Leads, quotes, invoices and orders on this machine. Add or change a record below; use one-click steps to follow up and get paid.", Theme.Small, Theme.Muted, 136, 15, 560, 20);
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
        _kindBox.SelectedIndexChanged += async (_, _) => await OnKindChangedAsync();
        filter.Controls.Add(_kindBox);
        filter.Controls.Add(Theme.MakeLabel("SEARCH", Theme.SmallBold, Theme.Muted, 238, 9, 56, 18));
        _search.Location = new Point(298, 5);
        _search.Width = 220;
        _search.BackColor = Theme.PanelAlt;
        _search.ForeColor = Theme.Text;
        _search.BorderStyle = BorderStyle.FixedSingle;
        _search.Font = Theme.Base;
        _search.PlaceholderText = "name, ref, status or date";
        _search.TextChanged += (_, _) => RenderRows();
        filter.Controls.Add(_search);

        var card = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(6), Margin = new Padding(0, 0, 0, 6) };
        Theme.StyleGrid(_grid);
        _grid.Dock = DockStyle.Fill;
        _grid.Columns.AddRange(new DataGridViewColumn[]
        {
            Theme.Column("ref", "Ref", 45, 60), Theme.Column("title", "Name / customer", 95, 120), Theme.Column("state", "Status", 45, 65),
            Theme.Column("amount", "Amount (USD)", 50, 75), Theme.Column("date", "Date", 55, 75), Theme.Column("detail", "Contact / detail", 75, 100),
        });
        _grid.SelectionChanged += (_, _) => OnRowSelected();
        card.Controls.Add(_grid);

        // Editor: add, change, advance or delete the selected record.
        _editor.Dock = DockStyle.Fill;
        _editor.BackColor = Theme.Panel;
        _editor.Margin = new Padding(0, 0, 0, 4);
        ConfigureBox(_nameBox, 10, 40, 260, false);
        ConfigureCombo(_statusBox, 282, 40, 120);
        ConfigureBox(_dateBox, 414, 40, 100, false);
        ConfigureBox(_valueBox, 606, 40, 90, false);
        ConfigureBox(_extraBox, 10, 86, 260, false);
        ConfigureBox(_sourceBox, 282, 86, 150, false);
        ConfigureBox(_linesBox, 10, 132, 680, true);
        _linesBox.Multiline = true;
        _linesBox.ScrollBars = ScrollBars.Vertical;
        _linesBox.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        _save = new GlowButton("SAVE", ButtonKind.Primary, 96) { Location = new Point(10, 196) };
        _save.Click += async (_, _) => await SaveAsync();
        _new = new GlowButton("NEW", ButtonKind.Secondary, 84) { Location = new Point(114, 196) };
        _new.Click += (_, _) => StartNew();
        _action = new GlowButton("", ButtonKind.Secondary, 170) { Location = new Point(206, 196) };
        _action.Click += async (_, _) => await RunActionAsync();
        _delete = new GlowButton("DELETE", ButtonKind.Danger, 100) { Location = new Point(600, 196), Anchor = AnchorStyles.Top | AnchorStyles.Right };
        _delete.Click += async (_, _) => await DeleteSelectedAsync();
        _editor.Controls.AddRange(new Control[]
        {
            _editTitle, _nameLabel, _nameBox, _statusLabel, _statusBox, _dateLabel, _dateBox, _valueLabel, _valueBox,
            _extraLabel, _extraBox, _sourceLabel, _sourceBox, _linesLabel, _linesBox, _save, _new, _action, _delete,
        });
        _editor.Resize += (_, _) =>
        {
            _linesBox.Width = Math.Max(200, _editor.ClientSize.Width - 20);
            _delete.Location = new Point(Math.Max(0, _editor.ClientSize.Width - _delete.Width - 10), 196);
        };

        _note.Dock = DockStyle.Fill;

        root.Controls.Add(header, 0, 0);
        root.Controls.Add(_summary, 0, 1);
        root.Controls.Add(filter, 0, 2);
        root.Controls.Add(card, 0, 3);
        root.Controls.Add(_editor, 0, 4);
        root.Controls.Add(_note, 0, 5);
        Controls.Add(root);

        _followUps = false;
        _kind = "leads";
        _form.StartNew("leads", DateTime.Today);
        ConfigureEditor();
        RefreshEnabled();
        _ = RefreshAsync();
    }

    private static void ConfigureBox(TextBox box, int x, int y, int width, bool mono)
    {
        box.Location = new Point(x, y);
        box.Width = width;
        box.BackColor = Theme.PanelAlt;
        box.ForeColor = Theme.Text;
        box.BorderStyle = BorderStyle.FixedSingle;
        box.Font = mono ? Theme.Mono : Theme.Base;
    }

    private static void ConfigureCombo(ComboBox box, int x, int y, int width)
    {
        box.DropDownStyle = ComboBoxStyle.DropDownList;
        box.Font = Theme.Base;
        box.BackColor = Theme.PanelAlt;
        box.ForeColor = Theme.Text;
        box.Location = new Point(x, y);
        box.Width = width;
    }

    private void RefreshEnabled()
    {
        bool on = _k7;
        _kindBox.Enabled = on;
        _search.Enabled = on;
        _grid.Enabled = on;
        _save.Enabled = on && !_followUps;
        _new.Enabled = on && !_followUps;
        _delete.Enabled = on && !_followUps;
        _action.Enabled = on && !_followUps;
        if (!on)
        {
            _save.Enabled = _new.Enabled = _delete.Enabled = _action.Enabled = false;
        }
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
                _records = new();
                RenderRows();
                _summary.ForeColor = Theme.Amber;
                _summary.Text = "Business records are off. Turn on the K7 switch to use them.";
                _note.ForeColor = Theme.Muted;
                _note.Text = "";
                return;
            }
            await LoadAllAsync();
        }
        finally { _busy = false; }
    }

    private async Task LoadAllAsync()
    {
        await LoadSummaryAsync();
        await LoadRowsAsync();
    }

    private async Task OnKindChangedAsync()
    {
        if (_suppressKindChange) return;
        var option = _kindBox.SelectedItem as KindOption ?? Kinds[0];
        _followUps = option.FollowUps;
        _kind = option.Kind;
        _editorRow.Height = _followUps ? 0 : 236;
        _editor.Visible = !_followUps;
        _form.StartNew(_kind, DateTime.Today);
        ConfigureEditor();
        await RefreshAsync();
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
        var option = _kindBox.SelectedItem as KindOption ?? Kinds[0];
        _followUps = option.FollowUps;
        _kind = option.Kind;
        try
        {
            var loaded = new List<BusinessRecord>();
            if (_followUps)
            {
                var due = await _runtime.Business.FollowUpsAsync();
                _followUpDay = due.On.Length > 0 ? due.On : "today";
                foreach (var item in due.FollowUps)
                    loaded.Add(new BusinessRecord { Id = item.Id, Name = item.Name, Stage = "follow-up", NextFollowUp = item.NextFollowUp });
                _note.ForeColor = loaded.Count == 0 ? Theme.Muted : Theme.Dim;
                _note.Text = loaded.Count == 0 ? "No open leads are due for a follow-up today." : InfoNote;
            }
            else
            {
                var list = await _runtime.Business.ListAsync(_kind);
                loaded.AddRange(list.Records);
                _note.ForeColor = loaded.Count == 0 ? Theme.Muted : Theme.Dim;
                _note.Text = loaded.Count == 0 ? $"No {option.Label.ToLowerInvariant()} recorded yet. Use NEW above to add one." : InfoNote;
            }
            _records = loaded;
            RenderRows();
        }
        catch (BridgeException e)
        {
            _records = new();
            RenderRows();
            _note.ForeColor = Theme.Red;
            _note.Text = $"Could not load {option.Label.ToLowerInvariant()} [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _records = new();
            RenderRows();
            _note.ForeColor = Theme.Red;
            _note.Text = $"Could not load {option.Label.ToLowerInvariant()}: {e.Message}";
        }
    }

    private void RenderRows()
    {
        _rendering = true;
        try
        {
            _grid.Rows.Clear();
            foreach (var row in BusinessEditor.Rows(_records, _followUps, _search.Text, _followUpDay))
            {
                int index = _grid.Rows.Add(row.Cells);
                _grid.Rows[index].Tag = row.Id;
                _grid.Rows[index].Cells["state"].Style.ForeColor = _followUps ? Theme.Amber : StateColor(_kind, row.Cells[2]);
            }
        }
        finally { _rendering = false; }
        SelectRow(_form.Editing?.Id);
    }

    private void SelectRow(string? id)
    {
        if (_followUps || _grid.Rows.Count == 0) return;
        _rendering = true;
        try
        {
            int pick = 0;
            if (!string.IsNullOrEmpty(id))
                for (int i = 0; i < _grid.Rows.Count; i++)
                    if (_grid.Rows[i].Tag as string == id) { pick = i; break; }
            _grid.ClearSelection();
            _grid.Rows[pick].Selected = true;
            _grid.CurrentCell = _grid.Rows[pick].Cells[0];
        }
        finally { _rendering = false; }
        var record = _grid.CurrentRow?.Tag is string current ? _records.FirstOrDefault(r => r.Id == current) : null;
        if (record is not null) FillEditor(record);
    }

    private void OnRowSelected()
    {
        if (_rendering || _busy || _followUps || !_k7) return;
        if (_grid.CurrentRow?.Tag is not string id) return;
        var record = _records.FirstOrDefault(r => r.Id == id);
        if (record is null || ReferenceEquals(record, _form.Editing)) return;
        FillEditor(record);
    }

    private void ConfigureEditor()
    {
        _statusBox.Items.Clear();
        foreach (var s in BusinessEditor.Statuses(_kind)) _statusBox.Items.Add(s);
        bool lead = _kind == "leads";
        _nameLabel.Text = lead ? "Lead name" : "Customer";
        _statusLabel.Text = lead ? "Stage" : "Status";
        _dateLabel.Text = _kind switch { "leads" => "Next follow-up (YYYY-MM-DD)", "quotes" => "Valid until (YYYY-MM-DD)", _ => "Due date (YYYY-MM-DD)" };
        _dateLabel.Visible = _dateBox.Visible = _kind != "orders";
        _valueLabel.Visible = _valueBox.Visible = lead;
        _extraLabel.Text = _kind switch { "leads" => "Contact", "orders" => "Tracking", _ => "Notes" };
        _sourceLabel.Visible = _sourceBox.Visible = lead;
        _linesLabel.Text = lead ? "Notes" : "Items: one line each — description | qty | price";
        UpdateActionButton();
    }

    /// <summary>Copies the on-screen fields into the editor logic before it checks or builds a payload.</summary>
    private void PullForm()
    {
        _form.Name = _nameBox.Text;
        _form.Extra = _extraBox.Text;
        _form.Source = _sourceBox.Text;
        _form.ValueText = _valueBox.Text;
        _form.Status = _statusBox.SelectedItem?.ToString() ?? "";
        _form.Date = _dateBox.Text;
        _form.Lines = _linesBox.Text;
    }

    /// <summary>Shows the editor logic's fields and title on screen.</summary>
    private void PushForm()
    {
        _editTitle.Text = _form.Title;
        _editTitle.ForeColor = Theme.Cyan;
        _nameBox.Text = _form.Name;
        _extraBox.Text = _form.Extra;
        _sourceBox.Text = _form.Source;
        _valueBox.Text = _form.ValueText;
        _dateBox.Text = _form.Date;
        _linesBox.Text = _form.Lines;
        int index = _statusBox.Items.IndexOf(_form.Status);
        _statusBox.SelectedIndex = index >= 0 ? index : 0;
    }

    private void StartNew()
    {
        if (_busy || !_k7 || _followUps) return;
        _form.StartNew(_kind, DateTime.Today);
        ConfigureEditor();
        PushForm();
        _rendering = true;
        try { _grid.ClearSelection(); } finally { _rendering = false; }
        _note.ForeColor = Theme.Dim;
        _note.Text = _kind == "leads" ? "Fill in the lead and press SAVE." : "Fill in the customer and at least one item line, then press SAVE. Due date defaults to 14 days from today.";
        _nameBox.Focus();
        UpdateActionButton();
    }

    private void FillEditor(BusinessRecord record)
    {
        _form.Load(_kind, record);
        ConfigureEditor();
        PushForm();
        UpdateActionButton();
    }

    private void UpdateActionButton()
    {
        string text = _k7 && !_followUps ? _form.ActionLabel : "";
        _action.Text = text.Length > 0 ? text : "STEP";
        _action.Visible = text.Length > 0;
    }

    private void SetButtons(bool on)
    {
        bool ready = on && _k7 && !_followUps;
        _save.Enabled = ready;
        _new.Enabled = ready;
        _delete.Enabled = ready;
        _action.Enabled = ready && _action.Visible;
        _refresh.Enabled = on;
    }

    private void Note(string text, bool error)
    {
        _note.ForeColor = error ? Theme.Red : Theme.Dim;
        _note.Text = text;
    }

    private async Task SaveAsync()
    {
        if (_busy || !_k7 || _followUps) return;
        PullForm();
        if (!_form.TryBuildPayload(out string kind, out var payload, out string error)) { Note(error, true); return; }
        await SubmitAsync(kind, payload, null, null);
    }

    /// <summary>Sends one payload, then reloads the summary and the current list with the saved row selected.</summary>
    private async Task<bool> SubmitAsync(string kind, Dictionary<string, object?> payload, string? switchToKind, string? successNote)
    {
        _busy = true;
        SetButtons(false);
        try
        {
            var saved = await _runtime.Business.SaveAsync(kind, payload);
            _log("business", $"Saved {kind} record '{saved.Title}'.");
            _status("Business record saved.");
            if (switchToKind is not null && switchToKind != _kind)
            {
                var option = Kinds.First(k => !k.FollowUps && k.Kind == switchToKind);
                _suppressKindChange = true;
                try { _kindBox.SelectedItem = option; } finally { _suppressKindChange = false; }
                _followUps = false;
                _kind = switchToKind;
                _editorRow.Height = 236;
                _editor.Visible = true;
                ConfigureEditor();
            }
            _form.Load(kind, saved);
            await LoadAllAsync();
            Note(successNote ?? ("Saved " + saved.Title + (saved.Number.Length > 0 ? " (" + saved.Number + ")" : "") + "."), false);
            return true;
        }
        catch (BridgeException e)
        {
            Note($"Could not save [{e.Code}]: {e.Message}", true);
            return false;
        }
        catch (Exception e)
        {
            Note("Could not save: " + e.Message, true);
            return false;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) { SetButtons(true); UpdateActionButton(); }
        }
    }

    private async Task RunActionAsync()
    {
        if (_busy || !_k7 || _followUps) return;
        PullForm();
        if (!_form.TryBuildAction(DateTime.Today, out string kind, out var payload, out string switchTo, out string note, out string error))
        {
            Note(error, true);
            return;
        }
        // The step note names the move (stage, status, invoice number), so show it after the save note.
        if (await SubmitAsync(kind, payload, switchTo.Length > 0 ? switchTo : null, null)) Note(note, false);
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
        if (_busy || !_k7 || _followUps) return;
        if (_grid.CurrentRow?.Tag is not string id || id.Length == 0) { Note("Pick a row to delete first.", true); return; }
        var record = _records.FirstOrDefault(r => r.Id == id);
        string label = record?.Title ?? _grid.CurrentRow.Cells["title"].Value?.ToString() ?? id;
        string singular = BusinessEditor.Singular(_kind);
        var answer = MessageBox.Show(this, $"Delete this {singular}?\n\n{label}\n\nIt is removed from business.json. This cannot be undone.", "Delete " + singular, MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2);
        if (answer != DialogResult.Yes) return;
        _busy = true;
        SetButtons(false);
        try
        {
            await _runtime.Business.DeleteAsync(_kind, id);
            _log("business", $"Deleted {_kind} record '{label}'.");
            _status("Business record deleted.");
            _form.StartNew(_kind, DateTime.Today);
            ConfigureEditor();
            PushForm();
            await LoadAllAsync();
            Note("Deleted " + label + ".", false);
        }
        catch (BridgeException e)
        {
            Note($"Could not delete [{e.Code}]: {e.Message}", true);
        }
        catch (Exception e)
        {
            Note("Could not delete: " + e.Message, true);
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) { SetButtons(true); UpdateActionButton(); }
        }
    }
}
