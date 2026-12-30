using Jarvis.App.Ui;
using Jarvis.Core.Agents;
using Jarvis.Core.Bridge;

namespace Jarvis.App.Views;

internal sealed class ChatView : UserControl
{
    private readonly AppRuntime _runtime;
    private readonly Action<string, string> _log;
    private readonly Action<string> _status;
    private readonly CockpitCore _core = new() { Dock = DockStyle.Fill };
    private readonly RichTextBox _transcript = new();
    private readonly TextBox _input = new();
    private readonly GlowButton _send;
    private readonly GlowButton _mic;
    private readonly GlowButton _voiceToggle;
    private readonly VoiceController _voice;
    private readonly Label _hint = Theme.MakeLabel("Ctrl+Enter sends  ·  risky actions (send, call, delete) always ask you first", Theme.Small, Theme.Dim);
    private bool _busy;

    public ChatView(AppRuntime runtime, Action<string, string> log, Action<string> status, VoiceController voice)
    {
        _runtime = runtime; _log = log; _status = status; _voice = voice;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;
        Margin = new Padding(0);

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 3, Margin = new Padding(0), Padding = new Padding(0) };
        root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 226));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 70));

        // Hero strip: reactor cockpit + role briefing.
        var hero = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg, Margin = new Padding(0, 0, 0, 8) };
        var intro = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg, Padding = new Padding(18, 10, 8, 4) };
        var title = Theme.MakeLabel("CHEF", Theme.Hero, Theme.Text, 0, 0, 400, 42);
        var sub = Theme.MakeLabel("One voice for you. Chef answers directly, forms a team with a named leader for bigger work, and inspects any agent at any time.", Theme.Base, Theme.Muted, 0, 42, 400, 44);
        var tips = Theme.MakeLabel(
            "Try:  “What is on my screen?”  ·  “Send the launch note to #ops”  ·  “Check two sources and compare the facts”\r\n" +
            "Every action is checked on the real screen or service. If a method fails, JARVIS tries a different one and never repeats the failed method. Unconfirmed results are never reported as success.\r\n" +
            "Ask for a team when the job is wide: research + posting + checking can run as parallel agents in the worker desktop, while this chat stays yours.",
            Theme.Small, Theme.Muted, 0, 92, 400, 84);
        intro.Controls.AddRange(new Control[] { title, sub, tips });
        intro.Resize += (_, _) =>
        {
            int w = Math.Max(200, intro.ClientSize.Width - 24);
            title.Width = w; sub.Width = w; tips.Width = w;
        };
        hero.Controls.Add(intro);
        hero.Controls.Add(_core);
        // Dock order: Fill first, then Left so both are laid out predictably.
        hero.Controls.SetChildIndex(intro, 0);
        hero.Controls.SetChildIndex(_core, 1);
        _core.Width = 270;

        // Transcript.
        var card = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0, 0, 0, 8), BackColor = Theme.Panel };
        _transcript.Dock = DockStyle.Fill;
        _transcript.BorderStyle = BorderStyle.None;
        _transcript.BackColor = Theme.Panel;
        _transcript.ForeColor = Theme.Text;
        _transcript.Font = Theme.Base;
        _transcript.ReadOnly = true;
        _transcript.DetectUrls = true;
        _transcript.ScrollBars = RichTextBoxScrollBars.Vertical;
        _transcript.TabStop = false;
        card.Controls.Add(_transcript);

        // Composer.
        var composer = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(8), Margin = new Padding(0), BackColor = Theme.Panel };
        var layout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 3, RowCount = 2, BackColor = Theme.Panel, Margin = new Padding(0) };
        layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        layout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 108));
        layout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 92));
        layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        layout.RowStyles.Add(new RowStyle(SizeType.Absolute, 18));
        _input.Dock = DockStyle.Fill;
        _input.Multiline = true;
        _input.BorderStyle = BorderStyle.None;
        _input.BackColor = Theme.PanelAlt;
        _input.ForeColor = Theme.Text;
        _input.Font = Theme.Base;
        _input.PlaceholderText = "Message the Chef…  (/resume <id>, /checkpoints)";
        _input.Margin = new Padding(4, 2, 8, 2);
        _input.KeyDown += async (_, e) => { if (e.Control && e.KeyCode == Keys.Enter) { e.SuppressKeyPress = true; await SendAsync(); } };
        _send = new GlowButton("SEND  ↵", ButtonKind.Primary, 96) { Dock = DockStyle.Fill, Margin = new Padding(0, 0, 0, 0) };
        _send.Click += async (_, _) => await SendAsync();
        // F1: microphone (speech to text) and the voice reply toggle (voice-by-default).
        var voiceColumn = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 2, BackColor = Theme.Panel, Margin = new Padding(4, 0, 0, 0), Padding = new Padding(0) };
        voiceColumn.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        voiceColumn.RowStyles.Add(new RowStyle(SizeType.Percent, 50));
        voiceColumn.RowStyles.Add(new RowStyle(SizeType.Percent, 50));
        _mic = new GlowButton("MIC", ButtonKind.Secondary, 84) { Dock = DockStyle.Fill, Margin = new Padding(0, 0, 0, 2), Font = Theme.SmallBold };
        _mic.Click += async (_, _) => await MicAsync();
        _voiceToggle = new GlowButton("VOICE ON", ButtonKind.Secondary, 84) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 0, 0), Font = Theme.SmallBold };
        _voiceToggle.Click += async (_, _) => await ToggleVoiceAsync();
        voiceColumn.Controls.Add(_mic, 0, 0);
        voiceColumn.Controls.Add(_voiceToggle, 0, 1);
        _hint.Dock = DockStyle.Fill;
        _hint.Font = Theme.Small;
        _hint.ForeColor = Theme.Dim;
        _hint.Margin = new Padding(4, 2, 0, 0);
        layout.Controls.Add(_input, 0, 0);
        layout.Controls.Add(_send, 1, 0);
        layout.Controls.Add(voiceColumn, 2, 0);
        layout.Controls.Add(_hint, 0, 1);
        layout.SetColumnSpan(_hint, 3);
        composer.Controls.Add(layout);

        root.Controls.Add(hero, 0, 0);
        root.Controls.Add(card, 0, 1);
        root.Controls.Add(composer, 0, 2);
        Controls.Add(root);

        Append("SYSTEM", "JARVIS is online. Chef is ready. Add a model key in Models if you have not yet; nothing is sent anywhere until you ask.");
        _voice.Changed += OnVoiceChanged;
        Disposed += (_, _) => _voice.Changed -= OnVoiceChanged;
        OnVoiceChanged();
        _ = _voice.RefreshAsync();
    }

    // ---------- F1: microphone and voice replies ----------
    private void OnVoiceChanged()
    {
        if (IsDisposed) return;
        if (InvokeRequired) { try { BeginInvoke(new Action(OnVoiceChanged)); } catch { } return; }
        bool on = _voice.Enabled;
        // K14: during local listening the MIC shows STOP and stays enabled so it cancels the call.
        bool localStop = _voice.IsLocalListening;
        _mic.Enabled = on && !_busy && (!_voice.IsBusy || localStop);
        _mic.Text = _voice.IsRecording || localStop ? "STOP" : "MIC";
        _voiceToggle.Enabled = on && !_voice.IsBusy;
        _voiceToggle.Text = !on ? "VOICE OFF" : _voice.AutoSpeak ? "VOICE ON" : "VOICE OFF";
        string voiceLine = !on ? "Voice is off (switch F1)."
            : _voice.Available && _voice.SttAvailable ? $"Voice: {_voice.VoiceName} · mic: cloud {_voice.SttModel}"
            : _voice.Available && _voice.LocalSpeech ? $"Voice: {_voice.VoiceName} · mic: Windows speech (local)"
            : _voice.LocalSpeech ? "Voice replies need an OpenAI key in Models. Mic is local Windows speech."
            : "Voice needs an OpenAI key in Models. No robotic fallback is used.";
        _hint.Text = "Ctrl+Enter sends  ·  risky actions always ask you first  ·  " + voiceLine;
        _core.VoiceLevel = _voice.Level;
        _core.EffectsOn = _runtime.Features.IsEnabled("F2");
    }

    private async Task MicAsync()
    {
        if (_busy || !_voice.Enabled) return;
        if (_voice.IsLocalListening)
        {
            if (_voice.CancelListening())
            {
                _log("voice", "Local listening was stopped.");
                _status("Voice input was stopped.");
            }
            OnVoiceChanged();
            return;
        }
        if (_voice.IsBusy) return;
        if (_voice.IsRecording)
        {
            _mic.Enabled = false;
            _status("Transcribing the recording…");
            var (text, error) = await _voice.StopListeningAsync();
            if (IsDisposed) return;
            if (error is not null)
            {
                Append("SYSTEM", "Voice input failed: " + error);
                _log("voice", "Voice input failed: " + error);
                _status("Voice input failed.");
            }
            else if (!string.IsNullOrWhiteSpace(text))
            {
                _input.Text = string.IsNullOrWhiteSpace(_input.Text) ? text : _input.Text.TrimEnd() + " " + text;
                _input.SelectionStart = _input.TextLength;
                _input.Focus();
                _log("voice", "Heard: " + Theme.Clip(text, 200));
                _status("Voice text is in the box. Press SEND or Ctrl+Enter.");
            }
            OnVoiceChanged();
            return;
        }
        // K14: local Windows speech first; the controller falls back to cloud recording.
        _mic.Enabled = false;
        _status(_voice.LocalSpeech ? "Listening with the Windows speech recognizer. Press STOP to stop. Speak now." : "Starting the microphone. Speak now.");
        var outcome = await _voice.ListenAsync();
        if (IsDisposed) return;
        if (outcome.Cancelled)
        {
            _log("voice", "Local listening was stopped.");
            _status("Voice input was stopped.");
        }
        else if (!string.IsNullOrWhiteSpace(outcome.Text))
        {
            string text = outcome.Text!.Trim();
            _input.Text = string.IsNullOrWhiteSpace(_input.Text) ? text : _input.Text.TrimEnd() + " " + text;
            _input.SelectionStart = _input.TextLength;
            _input.Focus();
            _log("voice", (outcome.Route == "local" ? "Heard (local): " : "Heard: ") + Theme.Clip(text, 200));
            _status("Voice text is in the box. Press SEND or Ctrl+Enter.");
        }
        else if (outcome.CloudRecording)
        {
            if (!string.IsNullOrWhiteSpace(outcome.LocalError))
                _log("voice", "Local speech failed: " + outcome.LocalError + " — using cloud speech.");
            _status("Listening with cloud speech. Press STOP to finish. Speak now.");
        }
        else
        {
            string error = outcome.Error ?? "Voice input failed.";
            Append("SYSTEM", "Voice input failed: " + error);
            _log("voice", "Voice input failed: " + error);
            _status("Voice input failed.");
        }
        OnVoiceChanged();
    }

    private async Task ToggleVoiceAsync()
    {
        string? error = await _voice.SetAutoSpeakAsync(!_voice.AutoSpeak);
        if (IsDisposed) return;
        if (error is not null)
        {
            Append("SYSTEM", "The voice setting was not saved: " + error);
            _log("voice", error);
            _status("The voice setting was not saved.");
        }
        else
        {
            _status(_voice.AutoSpeak ? "Voice replies are on. JARVIS speaks Chef's answers." : "Voice replies are off.");
        }
        OnVoiceChanged();
    }

    private async Task SpeakReplyAsync(string text)
    {
        if (!_voice.AutoSpeak || !_voice.Enabled) return;
        _status("Speaking the answer…");
        string? error = await _voice.SpeakAsync(Theme.Clip(text, 1500));
        if (IsDisposed) return;
        if (error is not null)
        {
            Append("SYSTEM", "Voice reply failed: " + error);
            _log("voice", "Voice reply failed: " + error);
            _status("Voice reply failed. The text answer is above.");
        }
        else _status("The voice reply finished. Press MIC to talk.");
    }

    private void Append(string role, string text)
    {
        if (IsDisposed) return;
        if (InvokeRequired) { BeginInvoke(new Action(() => Append(role, text))); return; }
        Color prefix = role switch { "CHEF" => Theme.Cyan, "YOU" => Theme.Violet, "SYSTEM" => Theme.Amber, _ => Theme.Muted };
        _transcript.SelectionStart = _transcript.TextLength;
        _transcript.SelectionLength = 0;
        _transcript.SelectionColor = prefix;
        _transcript.SelectionFont = Theme.SmallBold;
        _transcript.AppendText(role + "   " + DateTime.Now.ToString("HH:mm") + "\n");
        _transcript.SelectionColor = role == "SYSTEM" ? Theme.Muted : Theme.Text;
        _transcript.SelectionFont = Theme.Base;
        _transcript.AppendText((text ?? "").Trim() + "\n\n");
        _transcript.SelectionStart = _transcript.TextLength;
        _transcript.ScrollToCaret();
    }

    public void AddAssistantBroadcast(string text) => Append("CHEF", text);

    /// <summary>Chef was blocked or a send failed; shown without pretending it worked.</summary>
    public void AddSystemNote(string text) => Append("SYSTEM", text);

    private async Task SendAsync()
    {
        if (_busy) return;
        string text = _input.Text.Trim();
        if (text.Length == 0) return;
        _input.Clear();
        Append("YOU", text);
        _log("chat", "You: " + Theme.Clip(text, 200));
        SetBusy(true, "Chef is thinking…");
        try
        {
            if (text.Equals("/checkpoints", StringComparison.OrdinalIgnoreCase) || text.StartsWith("/checkpoints ", StringComparison.OrdinalIgnoreCase))
            {
                // J5: local list of saved task checkpoints; no model call.
                if (!_runtime.Features.IsEnabled("J5")) Append("SYSTEM", "Task checkpoints are off (J5 switch).");
                else
                {
                    var items = _runtime.Agents.GetCheckpoints();
                    if (items.Count == 0) Append("SYSTEM", "No saved task checkpoints yet.");
                    else Append("SYSTEM", "Saved task checkpoints: " + string.Join(" | ", items.Select(c => $"{c.Id} [{c.Status}] {c.Goal} ({c.Steps.Count} verified steps)")));
                }
            }
            else if (text.Equals("/resume", StringComparison.OrdinalIgnoreCase) || text.StartsWith("/resume ", StringComparison.OrdinalIgnoreCase))
            {
                // J5: continue an unfinished task from its last verified step.
                string id = text.Length > 7 ? text[7..].Trim() : "";
                string reply = await _runtime.Agents.ResumeCheckpointAsync(id.Length == 0 ? null : id);
                if (!string.IsNullOrWhiteSpace(reply))
                {
                    Append("CHEF", reply);
                    _log("chef", reply);
                    if (_voice.AutoSpeak && _voice.Enabled) _ = SpeakReplyAsync(reply);
                }
            }
            else
            {
                string reply = await _runtime.Agents.AskChefAsync(text, "main");
                if (!string.IsNullOrWhiteSpace(reply))
                {
                    Append("CHEF", reply);
                    _log("chef", reply);
                    // F1: voice-by-default. The reply is always shown as text too.
                    if (_voice.AutoSpeak && _voice.Enabled) _ = SpeakReplyAsync(reply);
                }
            }
        }
        catch (KeyNotFoundException e)
        {
            Append("SYSTEM", "Resume failed: " + e.Message);
            _log("error", e.Message);
        }
        catch (InvalidOperationException e)
        {
            Append("SYSTEM", "Resume failed: " + e.Message);
            _log("error", e.Message);
        }
        catch (BridgeException e)
        {
            string message = e.Code switch
            {
                "no_provider" => "No model provider is ready. Open Models, add a freeLLMAPI URL plus key or a direct provider key, then send again.",
                "no_route" => "No provider with available quota is ready for this request. Check Models and Usage, or wait for a quota reset.",
                "bridge_closed" => "The Python sidecar stopped. Restart JARVIS; the logs are under %LOCALAPPDATA%\\Jarvis\\logs.",
                _ => "The Chef could not answer: " + e.Message,
            };
            Append("SYSTEM", message);
            _log("error", e.Code + ": " + e.Message);
        }
        catch (Exception e)
        {
            Append("SYSTEM", "Something went wrong while contacting the Chef: " + e.Message);
            _log("error", e.Message);
        }
        finally
        {
            SetBusy(false, "Ready");
            if (!IsDisposed) _input.Focus();
        }
    }

    private void SetBusy(bool busy, string status)
    {
        _busy = busy;
        _send.Enabled = !busy;
        _input.Enabled = !busy;
        _send.Text = busy ? "…" : "SEND  ↵";
        _status(status);
    }

    public void UpdateCockpit(IReadOnlyList<AgentSnapshot> agents)
    {
        if (IsDisposed) return;
        var chef = agents.FirstOrDefault(a => a.Role == AgentRoles.Chef);
        var waiting = agents.FirstOrDefault(a => a.State == "WaitingOnAgent");
        bool teamWorking = agents.Any(a => a.Role != AgentRoles.Chef && (a.IsBusy || a.State == "WaitingOnAgent"));
        _core.EffectsOn = _runtime.Features.IsEnabled("F2");
        _core.VoiceLevel = _voice.Level;
        _core.Mood = _voice.IsSpeaking || _voice.IsListening ? Mood.Busy : (_busy || (chef?.IsBusy ?? false) || teamWorking ? Mood.Busy : Mood.Idle);
        _core.Headline = _voice.IsListening ? "LISTENING" : _voice.IsSpeaking ? "SPEAKING" : (_busy || (chef?.IsBusy ?? false) ? "PROCESSING" : teamWorking ? (waiting != null ? "WAITING ON AGENT" : "TEAM ACTIVE") : "STANDING BY");
        _core.Subline = _voice.IsListening ? "Press STOP to finish" : _voice.IsSpeaking ? "Press MIC to interrupt" : waiting != null ? $"Waiting on {waiting.Name} → {waiting.WaitingOn}" : teamWorking ? "Agents are working in parallel" : "JARVIS · local first";
        _core.Invalidate();
    }
}
