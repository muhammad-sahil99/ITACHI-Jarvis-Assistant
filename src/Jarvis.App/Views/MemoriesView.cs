using Jarvis.App.Ui;
using Jarvis.Core.Memory;

namespace Jarvis.App.Views;

/// <summary>E1: view, edit and delete long-term memories and past episodes.</summary>
internal sealed class MemoriesView : UserControl
{
    private readonly AppRuntime _runtime;
    private readonly Action<string> _log;
    private readonly Action<string> _status;
    private readonly DataGridView _memories = new();
    private readonly DataGridView _episodes = new();
    private readonly TextBox _ns = new();
    private readonly TextBox _key = new();
    private readonly TextBox _content = new();
    private readonly GlowButton _save;
    private readonly GlowButton _delete;
    private readonly GlowButton _deleteEpisode;
    private readonly GlowButton _refresh;
    private readonly Label _note = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 600, 20);
    private MemoryEntry? _editing;
    private List<EpisodicEntry> _episodeRows = new();
    private bool _loading;
    private bool _busy;

    public MemoriesView(AppRuntime runtime, Action<string> log, Action<string> status)
    {
        _runtime = runtime;
        _log = log;
        _status = status;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 4, Margin = new Padding(0) };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 55));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 150));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 45));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        header.Controls.Add(Theme.MakeLabel("MEMORY", Theme.Heading, Theme.Text, 2, 4, 130, 28));
        header.Controls.Add(Theme.MakeLabel("Long-term facts, past episodes, and the controls to edit or delete them. Episodes are kept apart from facts.", Theme.Small, Theme.Muted, 136, 15, 620, 20));

        Theme.StyleGrid(_memories);
        _memories.Dock = DockStyle.Fill;
        _memories.Columns.AddRange(new DataGridViewColumn[]
        {
            Theme.Column("ns", "NAMESPACE", 14, 90), Theme.Column("key", "KEY", 18, 110), Theme.Column("content", "CONTENT", 48, 200),
            Theme.Column("tags", "TAGS", 12, 60), Theme.Column("updated", "UPDATED", 16, 120),
        });
        _memories.SelectionChanged += (_, _) => LoadSelection();
        var memoryCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(6), Margin = new Padding(0, 0, 0, 8) };
        memoryCard.Controls.Add(_memories);

        var editCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10, 8, 10, 8), Margin = new Padding(0, 0, 0, 8) };
        var editLayout = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Panel, ColumnCount = 5, RowCount = 3, Margin = new Padding(0) };
        editLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 74));
        editLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 30));
        editLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 48));
        editLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 70));
        editLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 280));
        editLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 30));
        editLayout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        editLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 24));
        foreach (var box in new[] { _ns, _key })
        {
            box.Dock = DockStyle.Fill; box.Font = Theme.Base; box.BackColor = Theme.PanelAlt; box.ForeColor = Theme.Text; box.BorderStyle = BorderStyle.FixedSingle; box.Margin = new Padding(0, 3, 8, 3);
        }
        _content.Dock = DockStyle.Fill; _content.Multiline = true; _content.ScrollBars = ScrollBars.Vertical; _content.Font = Theme.Base;
        _content.BackColor = Theme.PanelAlt; _content.ForeColor = Theme.Text; _content.BorderStyle = BorderStyle.FixedSingle; _content.Margin = new Padding(0, 3, 8, 3);
        editLayout.Controls.Add(Theme.MakeLabel("NAMESPACE", Theme.SmallBold, Theme.Muted, 0, 8, 70, 18), 0, 0);
        editLayout.Controls.Add(_ns, 1, 0);
        editLayout.Controls.Add(Theme.MakeLabel("KEY", Theme.SmallBold, Theme.Muted, 0, 8, 40, 18), 2, 0);
        editLayout.Controls.Add(_key, 3, 0);
        editLayout.Controls.Add(Theme.MakeLabel("CONTENT", Theme.SmallBold, Theme.Muted, 0, 8, 70, 18), 0, 1);
        editLayout.Controls.Add(_content, 1, 1);
        editLayout.SetColumnSpan(_content, 3);

        var buttons = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false, BackColor = Theme.Panel, Margin = new Padding(10, 0, 0, 0) };
        _save = new GlowButton("SAVE MEMORY", ButtonKind.Primary, 168) { Margin = new Padding(0, 0, 0, 6) };
        _delete = new GlowButton("DELETE MEMORY", ButtonKind.Danger, 168) { Margin = new Padding(0, 0, 0, 6) };
        _refresh = new GlowButton("REFRESH", ButtonKind.Secondary, 168) { Margin = new Padding(0, 0, 0, 6) };
        _save.Click += async (_, _) => await SaveAsync();
        _delete.Click += async (_, _) => await DeleteMemoryAsync();
        _refresh.Click += async (_, _) => await RefreshAsync();
        buttons.Controls.AddRange(new Control[] { _save, _delete, _refresh });
        editLayout.Controls.Add(buttons, 4, 0);
        editLayout.SetRowSpan(buttons, 2);
        _note.Dock = DockStyle.Fill;
        editLayout.Controls.Add(_note, 0, 2);
        editLayout.SetColumnSpan(_note, 5);
        editCard.Controls.Add(editLayout);

        var episodeWrap = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 2, RowCount = 2, Margin = new Padding(0) };
        episodeWrap.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        episodeWrap.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 168));
        episodeWrap.RowStyles.Add(new RowStyle(SizeType.Absolute, 28));
        episodeWrap.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        var episodeTitle = Theme.MakeLabel("PAST EPISODES", Theme.SmallBold, Theme.Cyan, 2, 4, 220, 20);
        _deleteEpisode = new GlowButton("DELETE EPISODE", ButtonKind.Danger, 158) { Dock = DockStyle.Fill, Margin = new Padding(0, 0, 0, 4) };
        _deleteEpisode.Click += async (_, _) => await DeleteEpisodeAsync();
        Theme.StyleGrid(_episodes);
        _episodes.Dock = DockStyle.Fill;
        _episodes.Columns.AddRange(new DataGridViewColumn[]
        {
            Theme.Column("id", "ID", 7, 40), Theme.Column("when", "WHEN", 16, 120), Theme.Column("scope", "SCOPE", 14, 80),
            Theme.Column("agent", "AGENT", 12, 70), Theme.Column("kind", "KIND", 9, 50), Theme.Column("title", "TITLE", 18, 100), Theme.Column("content", "CONTENT", 34, 160),
        });
        var episodeCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(6), Margin = new Padding(0) };
        episodeCard.Controls.Add(_episodes);
        episodeWrap.Controls.Add(episodeTitle, 0, 0);
        episodeWrap.Controls.Add(_deleteEpisode, 1, 0);
        episodeWrap.Controls.Add(episodeCard, 0, 1);
        episodeWrap.SetColumnSpan(episodeCard, 2);

        root.Controls.Add(header, 0, 0);
        root.Controls.Add(memoryCard, 0, 1);
        root.Controls.Add(editCard, 0, 2);
        root.Controls.Add(episodeWrap, 0, 3);
        Controls.Add(root);
        RefreshEnabled();
    }

    private bool EnabledBySwitch => _runtime.Features.IsEnabled("E1");

    private void RefreshEnabled()
    {
        bool on = EnabledBySwitch;
        _save.Enabled = on;
        _delete.Enabled = on;
        _deleteEpisode.Enabled = on;
        _refresh.Enabled = on;
        _ns.Enabled = _key.Enabled = _content.Enabled = on;
        _note.ForeColor = on ? Theme.Muted : Theme.Amber;
        if (!on) _note.Text = "The E1 memory switch is off. Turn it on in features.json to manage memory here.";
    }

    public async Task RefreshAsync()
    {
        if (IsDisposed) return;
        RefreshEnabled();
        if (!EnabledBySwitch || _busy) return;
        _busy = true;
        try
        {
            var memories = await _runtime.Memory.ListAsync(null, 300).ConfigureAwait(true);
            var episodes = await _runtime.Memory.ListEpisodesAsync(null, 200).ConfigureAwait(true);
            if (IsDisposed) return;
            _loading = true;
            _episodeRows = episodes.ToList();
            _memories.Rows.Clear();
            foreach (var m in memories)
            {
                int i = _memories.Rows.Add(m.Namespace, m.Key, m.Content.Replace("\r", " ").Replace("\n", " "), m.Tags, m.UpdatedAt.ToLocalTime().ToString("yyyy-MM-dd HH:mm"));
                _memories.Rows[i].Tag = m;
            }
            _episodes.Rows.Clear();
            foreach (var e in _episodeRows)
            {
                int i = _episodes.Rows.Add(e.Id.ToString(), e.CreatedAt.ToLocalTime().ToString("yyyy-MM-dd HH:mm"), e.Scope, e.Agent, e.Kind, e.Title, e.Content.Replace("\r", " ").Replace("\n", " "));
                _episodes.Rows[i].Tag = e;
            }
            _loading = false;
            if (EnabledBySwitch) _note.Text = $"{memories.Count} memories, {episodes.Count} episodes in the local database.";
        }
        catch (Exception e)
        {
            _note.Text = "Memory could not be loaded: " + e.Message;
        }
        finally
        {
            _loading = false;
            _busy = false;
        }
    }

    private MemoryEntry? SelectedMemory => _memories.CurrentRow?.Tag as MemoryEntry;

    private void LoadSelection()
    {
        if (_loading || IsDisposed) return;
        var memory = SelectedMemory;
        if (memory is null) return;
        _editing = memory;
        _ns.Text = memory.Namespace;
        _key.Text = memory.Key;
        _content.Text = memory.Content;
    }

    private async Task SaveAsync()
    {
        if (_busy || IsDisposed || !EnabledBySwitch) return;
        string ns = _ns.Text.Trim();
        string key = _key.Text.Trim();
        string content = _content.Text.Trim();
        if (ns.Length == 0 || key.Length == 0 || content.Length == 0)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Namespace, key and content are all needed to save a memory.";
            return;
        }
        _busy = true;
        try
        {
            var previous = _editing;
            if (previous is not null && (previous.Namespace != ns || previous.Key != key))
                await _runtime.Memory.ForgetAsync(previous.Namespace, previous.Key).ConfigureAwait(true);
            var existing = previous is not null && previous.Namespace == ns && previous.Key == key ? previous : null;
            var saved = await _runtime.Memory.RememberAsync(ns, key, content, existing?.Tags ?? "", existing?.Importance ?? 0.6, "user").ConfigureAwait(true);
            _editing = saved;
            _note.ForeColor = Theme.Muted;
            _note.Text = $"Saved '{ns}/{key}' at {saved.UpdatedAt.ToLocalTime():HH:mm:ss}.";
            _log($"[memory] saved {ns}/{key}");
            _status("Memory saved.");
            _busy = false;
            await RefreshAsync().ConfigureAwait(true);
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "The memory was not saved: " + e.Message;
        }
        finally
        {
            _busy = false;
        }
    }

    private async Task DeleteMemoryAsync()
    {
        if (_busy || IsDisposed || !EnabledBySwitch) return;
        var memory = SelectedMemory;
        if (memory is null)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Select a memory row first.";
            return;
        }
        _busy = true;
        try
        {
            bool removed = await _runtime.Memory.ForgetAsync(memory.Namespace, memory.Key).ConfigureAwait(true);
            _editing = null;
            _ns.Text = _key.Text = _content.Text = "";
            _note.ForeColor = Theme.Muted;
            _note.Text = removed ? $"Deleted '{memory.Namespace}/{memory.Key}'." : "That memory was already gone.";
            _log($"[memory] deleted {memory.Namespace}/{memory.Key}");
            _status("Memory deleted.");
            _busy = false;
            await RefreshAsync().ConfigureAwait(true);
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "The memory was not deleted: " + e.Message;
        }
        finally
        {
            _busy = false;
        }
    }

    private async Task DeleteEpisodeAsync()
    {
        if (_busy || IsDisposed || !EnabledBySwitch) return;
        if (_episodes.CurrentRow?.Tag is not EpisodicEntry episode)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Select an episode row first.";
            return;
        }
        _busy = true;
        try
        {
            bool removed = await _runtime.Memory.DeleteEpisodeAsync(episode.Id).ConfigureAwait(true);
            _note.ForeColor = Theme.Muted;
            _note.Text = removed ? $"Deleted episode {episode.Id}." : "That episode was already gone.";
            _log($"[memory] deleted episode {episode.Id}");
            _busy = false;
            await RefreshAsync().ConfigureAwait(true);
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "The episode was not deleted: " + e.Message;
        }
        finally
        {
            _busy = false;
        }
    }
}
