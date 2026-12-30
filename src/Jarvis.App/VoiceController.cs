using System.Text.Json;
using Jarvis.App.Ui;
using Jarvis.Core.Bridge;
using Jarvis.Core.Voice;

namespace Jarvis.App;

/// <summary>
/// F1: the voice loop in the cockpit. Speak sends text to the sidecar's neural TTS and
/// plays the mp3 through Windows audio. Listen records the microphone with MCI, then asks
/// the sidecar to transcribe the WAV. Interruption stops playback at once. Every failure
/// is reported as an error text; nothing pretends it played or heard anything.
/// </summary>
internal sealed class VoiceController
{
    private readonly AppRuntime _runtime;
    private readonly SoundBank _sounds;
    private bool _available, _sttAvailable, _autoSpeak;
    private string _voiceName = "", _sttModel = "", _note = "";
    private bool _speaking, _listening, _recording, _busy, _localListening;
    private int _speakSerial;
    private string _recordingPath = "";
    private CancellationTokenSource? _listenCts, _speakCts;

    public VoiceController(AppRuntime runtime, SoundBank sounds)
    {
        _runtime = runtime;
        _sounds = sounds;
    }

    public event Action? Changed;

    public bool Enabled => _runtime.Features.IsEnabled("F1");
    public bool Available => Enabled && _available;
    public bool SttAvailable => Enabled && _sttAvailable;
    /// <summary>K14: the built-in Windows speech recognizer can run on this PC (a separate switch).</summary>
    public bool LocalSpeech => Enabled && _runtime.Features.IsEnabled("K14");
    public bool AutoSpeak => _autoSpeak;
    public string VoiceName => _voiceName;
    public string SttModel => _sttModel;
    public string Note => _note;
    public bool IsSpeaking => _speaking;
    public bool IsListening => _listening;
    public bool IsRecording => _recording;
    /// <summary>K14: the local Windows recognizer is listening now; STOP can cancel it.</summary>
    public bool IsLocalListening => _localListening;
    public bool IsBusy => _busy;

    /// <summary>0..1 level for the HUD; it rises while JARVIS speaks or listens.</summary>
    public float Level => _speaking ? 0.85f : _listening ? 0.6f : 0f;

    private void Notify() { try { Changed?.Invoke(); } catch { } }

    private static string Str(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : "";

    private void ApplyStatus(JsonElement status)
    {
        if (status.ValueKind != JsonValueKind.Object) return;
        _available = status.TryGetProperty("available", out var a) && a.ValueKind == JsonValueKind.True;
        _sttAvailable = status.TryGetProperty("stt_available", out var s) && s.ValueKind == JsonValueKind.True;
        _autoSpeak = status.TryGetProperty("auto_speak", out var auto) && auto.ValueKind == JsonValueKind.True;
        _voiceName = Str(status, "voice");
        _sttModel = Str(status, "stt_model");
        _note = Str(status, "note");
    }

    public async Task RefreshAsync()
    {
        if (!Enabled) { _available = false; _note = "The F1 voice switch is off."; Notify(); return; }
        try
        {
            var data = await _runtime.Bridge.CallAsync("voice.status", null, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            ApplyStatus(data);
        }
        catch (BridgeException e)
        {
            _available = false;
            _note = e.Message;
        }
        catch (Exception)
        {
            _available = false;
            _note = "Voice status could not be read.";
        }
        Notify();
    }

    public async Task<string?> SetAutoSpeakAsync(bool autoSpeak)
    {
        if (!Enabled) return "The F1 voice switch is off.";
        try
        {
            var data = await _runtime.Bridge.CallAsync("voice.preferences", new Dictionary<string, object?> { ["patch"] = new Dictionary<string, object?> { ["auto_speak"] = autoSpeak } }, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("status", out var status)) ApplyStatus(status);
            Notify();
            return null;
        }
        catch (BridgeException e)
        {
            Notify();
            return e.Message;
        }
        catch (Exception e)
        {
            Notify();
            return e.Message;
        }
    }

    /// <summary>Stop any speech or recording at once. Used for interruption before listening.</summary>
    public void Interrupt()
    {
        _speakSerial++;
        // F1: stop the pending sentence synthesis or playback wait of the old reply.
        try { _speakCts?.Cancel(); } catch { }
        if (_speaking)
        {
            VoiceIo.StopPlayback();
            _speaking = false;
            Notify();
        }
        // K14: cancelling during local listening stops the recognizer call and skips the cloud fallback.
        if (_localListening)
        {
            _localListening = false;
            try { _listenCts?.Cancel(); } catch { }
        }
        // H6: closing or interrupting must not leave the microphone indicator on.
        if (_recording || _listening)
        {
            _recording = false;
            _listening = false;
            _ = SetMicAsync(false);
            Notify();
        }
    }

    /// <summary>H6: tell the sidecar that JARVIS is recording the microphone (or has stopped).</summary>
    private async Task SetMicAsync(bool active)
    {
        if (!_runtime.Features.IsEnabled("H6")) return;
        try
        {
            await _runtime.Bridge.CallAsync("guard.mic", new Dictionary<string, object?> { ["active"] = active, ["reason"] = "voice input" }, TimeSpan.FromSeconds(3)).ConfigureAwait(false);
        }
        catch { /* the guard indicator is advisory; never block recording or stopping on it */ }
    }

    /// <summary>Speak text with neural TTS. Returns an error text, or null when the audio started.</summary>
    public async Task<string?> SpeakAsync(string text)
    {
        if (!Enabled) return null;
        if (string.IsNullOrWhiteSpace(text)) return null;
        if (!_available)
        {
            await RefreshAsync().ConfigureAwait(true);
            if (!_available) return _note.Length > 0 ? _note : "Natural voice needs an OpenAI key in Models.";
        }
        if (_busy) return "A voice request is already running.";
        var chunks = ReplySpeech.Split(text);
        if (chunks.Count == 0) return null;
        // A new reply replaces the old speech: interruption, never two voices at once.
        Interrupt();
        int serial = ++_speakSerial;
        var cts = new CancellationTokenSource();
        _speakCts = cts;
        try
        {
            // F1: one TTS call per sentence, synthesized ahead while the last clip plays.
            string? error = await ChunkSpeechRunner.RunAsync(
                chunks,
                synthesize: async (chunk, ct) =>
                {
                    var data = await _runtime.Bridge.CallAsync("voice.speak", new Dictionary<string, object?> { ["text"] = chunk }, TimeSpan.FromSeconds(90), ct).ConfigureAwait(true);
                    string path = Str(data, "path");
                    return new SpeechAudio(path, path.Length == 0 ? "The voice provider returned no audio file." : null);
                },
                playToEnd: async (path, ct) =>
                {
                    if (serial != _speakSerial) return null;
                    string playError = VoiceIo.PlayFile(path);
                    if (playError.Length > 0) return playError;
                    _speaking = true;
                    Notify();
                    // Real end of playback from the audio device, not a guessed text length.
                    return await VoiceIo.WaitForPlaybackEndAsync(() => serial == _speakSerial, ct).ConfigureAwait(true);
                },
                cancel: cts.Token).ConfigureAwait(true);
            // A newer reply or an interruption owns the state now.
            return serial == _speakSerial ? error : null;
        }
        catch (BridgeException e)
        {
            return e.Message;
        }
        catch (Exception e)
        {
            return e.Message;
        }
        finally
        {
            if (ReferenceEquals(_speakCts, cts)) _speakCts = null;
            cts.Dispose();
            if (serial == _speakSerial)
            {
                if (_speaking)
                {
                    _speaking = false;
                    Notify();
                }
            }
        }
    }

    public void MarkSpeaking(bool speaking)
    {
        _speaking = speaking;
        Notify();
    }

    /// <summary>
    /// K14: one MIC press. Try local Windows speech first; when the local recognizer is
    /// missing or fails, fall back to cloud recording (the user presses STOP to transcribe).
    /// </summary>
    public async Task<VoiceInputOutcome> ListenAsync()
    {
        if (!Enabled) return new VoiceInputOutcome { Error = "The F1 voice switch is off." };
        if (_busy) return new VoiceInputOutcome { Error = "A voice request is already running." };
        if (_recording) return new VoiceInputOutcome { Error = "The microphone is already recording." };
        _busy = true;
        // A new MIC press stops any reply that is still playing or synthesizing.
        if (_speaking) Interrupt();
        bool local = LocalSpeech;
        var cts = new CancellationTokenSource();
        _listenCts = cts;
        if (local) { _listening = true; _localListening = true; Notify(); }
        try
        {
            bool cloud = SttAvailable;
            var outcome = await VoiceInputRouter.ListenAsync(
                localEnabled: local,
                local: () => ListenOnPcAsync(cts.Token),
                cloudAvailable: cloud,
                startCloudRecording: localError =>
                {
                    // K14 failed; use the cloud route: record with MCI, then STOP calls voice.transcribe.
                    _localListening = false;
                    Interrupt();
                    string recordError = VoiceIo.StartRecording();
                    if (recordError.Length > 0) return (false, recordError);
                    _recording = true;
                    _listening = true;
                    _ = SetMicAsync(true);
                    _recordingPath = Path.Combine(_runtime.Home, "voice", "input-" + DateTime.Now.ToString("yyyyMMdd-HHmmss") + ".wav");
                    _sounds.Play("listen");
                    return (true, null);
                },
                cancel: cts.Token).ConfigureAwait(true);
            // Cloud speech may become ready after the first status refresh.
            if (!cloud && outcome.Error == VoiceInputRouter.CloudNeedsKey) _ = RefreshAsync();
            return outcome;
        }
        finally
        {
            _localListening = false;
            if (ReferenceEquals(_listenCts, cts)) _listenCts = null;
            cts.Dispose();
            if (!_recording) _listening = false;
            _busy = false;
            Notify();
        }
    }

    /// <summary>
    /// K14: STOP during local listening. Cancels the pending voice.listen_local call so the
    /// MIC stops at once, and keeps the cloud fallback off. Returns false when local was not listening.
    /// </summary>
    public bool CancelListening()
    {
        if (!_localListening) return false;
        _localListening = false;
        _listening = false;
        try { _listenCts?.Cancel(); } catch { }
        Notify();
        return true;
    }

    /// <summary>K14: one short request recognised on this PC by the built-in Windows recognizer.</summary>
    private async Task<(string? Text, string? Error)> ListenOnPcAsync(CancellationToken ct)
    {
        try
        {
            var data = await _runtime.Bridge.CallAsync("voice.listen_local", new Dictionary<string, object?> { ["seconds"] = 8 }, TimeSpan.FromSeconds(60), ct).ConfigureAwait(true);
            string text = Str(data, "text").Trim();
            bool heard = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("heard", out var h) && h.ValueKind == JsonValueKind.True;
            bool accepted = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("accepted", out var a) && a.ValueKind == JsonValueKind.True;
            if (accepted && text.Length > 0) return (text, null);
            if (!heard) return (null, "The local Windows recognizer heard nothing.");
            if (!accepted) return (null, "The local Windows recognizer was not sure of the words.");
            return (null, "The local Windows recognizer returned no text.");
        }
        catch (OperationCanceledException)
        {
            return (null, "Local Windows speech was stopped.");
        }
        catch (BridgeException e)
        {
            return (null, e.Message);
        }
        catch (Exception)
        {
            return (null, "Local Windows speech could not run.");
        }
    }

    /// <summary>Start recording from the microphone. Returns an error text, or null when recording.</summary>
    public string? StartListening()
    {
        if (!Enabled) return "The F1 voice switch is off.";
        if (_recording) return null;
        if (!_sttAvailable)
        {
            _ = RefreshAsync();
            return "Speech-to-text needs an OpenAI key in Models.";
        }
        Interrupt();
        string error = VoiceIo.StartRecording();
        if (error.Length > 0) return error;
        _recording = true;
        _listening = true;
        _ = SetMicAsync(true);
        _recordingPath = Path.Combine(_runtime.Home, "voice", "input-" + DateTime.Now.ToString("yyyyMMdd-HHmmss") + ".wav");
        _sounds.Play("listen");
        Notify();
        return null;
    }

    /// <summary>Stop recording and transcribe the WAV. Returns (text, error).</summary>
    public async Task<(string? Text, string? Error)> StopListeningAsync()
    {
        if (!_recording) return (null, "The microphone is not recording.");
        string path = _recordingPath;
        _recording = false;
        _listening = false;
        _ = SetMicAsync(false);
        Notify();
        string recordError = VoiceIo.StopRecording(path);
        if (recordError.Length > 0)
        {
            _sounds.Play("error");
            return (null, recordError);
        }
        return await TranscribeAsync(path).ConfigureAwait(true);
    }

    public async Task<(string? Text, string? Error)> TranscribeAsync(string path)
    {
        try
        {
            var data = await _runtime.Bridge.CallAsync("voice.transcribe", new Dictionary<string, object?> { ["path"] = path }, TimeSpan.FromSeconds(120)).ConfigureAwait(true);
            string text = Str(data, "text").Trim();
            if (text.Length == 0) return (null, "The speech provider returned no text.");
            return (text, null);
        }
        catch (BridgeException e)
        {
            return (null, e.Message);
        }
        catch (Exception e)
        {
            return (null, e.Message);
        }
    }
}
