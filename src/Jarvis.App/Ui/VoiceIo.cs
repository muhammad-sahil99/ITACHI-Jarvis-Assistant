using System.Runtime.InteropServices;
using System.Text;

namespace Jarvis.App.Ui;

/// <summary>
/// F1/F2: Windows audio input, playback and sound effects through winmm.
/// Every call returns "" on success or a short error text. On a non-Windows host it
/// reports that audio is not available instead of pretending it played or recorded.
/// </summary>
internal static class VoiceIo
{
    [DllImport("winmm.dll", CharSet = CharSet.Unicode)]
    private static extern int mciSendString(string command, StringBuilder? returnValue, int returnLength, IntPtr callback);

    [DllImport("winmm.dll", CharSet = CharSet.Unicode)]
    private static extern bool PlaySound(string? sound, IntPtr module, uint flags);

    private const uint SND_FILENAME = 0x00020000, SND_ASYNC = 0x0001, SND_NODEFAULT = 0x0002;
    private const string PlayAlias = "jv_tts";
    private const string RecordAlias = "jv_rec";

    public static bool Supported => OperatingSystem.IsWindows();

    private static string Mci(string command)
    {
        if (!Supported) return "Audio needs Windows.";
        try
        {
            int code = mciSendString(command, null, 0, IntPtr.Zero);
            if (code == 0) return "";
            var buffer = new StringBuilder(160);
            mciSendString("error " + command.Split(' ')[1] + " open", buffer, buffer.Capacity, IntPtr.Zero);
            string text = buffer.Length > 0 ? buffer.ToString() : "MCI error " + code;
            return "Audio command failed: " + text;
        }
        catch (Exception e) when (e is DllNotFoundException or EntryPointNotFoundException)
        {
            return "The Windows audio API is not available.";
        }
    }

    /// <summary>Start playing an mp3 or wav file. Replaces any current speech.</summary>
    public static string PlayFile(string path)
    {
        if (!Supported) return "Audio needs Windows.";
        if (string.IsNullOrWhiteSpace(path) || path.Contains('"') || !File.Exists(path)) return "The speech file was not found.";
        Mci("close " + PlayAlias);
        string type = Path.GetExtension(path).Equals(".wav", StringComparison.OrdinalIgnoreCase) ? "waveaudio" : "mpegvideo";
        string open = Mci($"open \"{path}\" type {type} alias {PlayAlias}");
        if (open.Length > 0) return open;
        return Mci($"play {PlayAlias}");
    }

    public static void StopPlayback()
    {
        if (!Supported) return;
        Mci("stop " + PlayAlias);
        Mci("close " + PlayAlias);
    }

    /// <summary>F1: the MCI playback state: "playing", "paused", "stopped" or "" when unknown.</summary>
    public static string PlaybackMode()
    {
        if (!Supported) return "";
        try
        {
            var buffer = new StringBuilder(32);
            int code = mciSendString("status " + PlayAlias + " mode", buffer, buffer.Capacity, IntPtr.Zero);
            return code == 0 ? buffer.ToString().Trim().ToLowerInvariant() : "";
        }
        catch (Exception e) when (e is DllNotFoundException or EntryPointNotFoundException)
        {
            return "";
        }
    }

    /// <summary>
    /// F1: wait until MCI reports that the clip is no longer playing. MCI gives no end
    /// callback, so this checks its real state instead of guessing from the text length.
    /// </summary>
    public static async Task<string?> WaitForPlaybackEndAsync(Func<bool> stillCurrent, CancellationToken cancel = default)
    {
        while (true)
        {
            if (cancel.IsCancellationRequested || !stillCurrent()) return null;
            if (PlaybackMode() != "playing") return null;
            try { await Task.Delay(75, cancel).ConfigureAwait(true); }
            catch (OperationCanceledException) { return null; }
        }
    }

    public static string StartRecording()
    {
        if (!Supported) return "Audio needs Windows.";
        Mci("close " + RecordAlias);
        string open = Mci($"open new type waveaudio alias {RecordAlias}");
        if (open.Length > 0) return open;
        Mci($"set {RecordAlias} time format milliseconds");
        string record = Mci($"record {RecordAlias}");
        if (record.Length > 0) Mci("close " + RecordAlias);
        return record;
    }

    /// <summary>Stop the microphone and save the recording as a WAV file.</summary>
    public static string StopRecording(string path)
    {
        if (!Supported) return "Audio needs Windows.";
        if (string.IsNullOrWhiteSpace(path) || path.Contains('"')) return "The recording path is not valid.";
        Mci("stop " + RecordAlias);
        Directory.CreateDirectory(System.IO.Path.GetDirectoryName(System.IO.Path.GetFullPath(path))!);
        if (File.Exists(path)) File.Delete(path);
        string save = Mci($"save {RecordAlias} \"{path}\"");
        Mci("close " + RecordAlias);
        if (save.Length > 0) return save;
        return File.Exists(path) && new FileInfo(path).Length > 44 ? "" : "No audio was recorded. Check the microphone.";
    }

    /// <summary>F2: play one short WAV effect asynchronously.</summary>
    public static bool PlayWav(string path)
    {
        if (!Supported || string.IsNullOrWhiteSpace(path) || !File.Exists(path)) return false;
        try { return PlaySound(path, IntPtr.Zero, SND_FILENAME | SND_ASYNC | SND_NODEFAULT); }
        catch { return false; }
    }
}

/// <summary>F2: loads the generated WAV effects once and plays them by name.</summary>
internal sealed class SoundBank
{
    private readonly AppRuntime _runtime;
    private readonly Dictionary<string, string> _paths = new(StringComparer.OrdinalIgnoreCase);
    private bool _loaded;

    public SoundBank(AppRuntime runtime) { _runtime = runtime; }

    public async Task LoadAsync()
    {
        if (!_runtime.Features.IsEnabled("F2") || !VoiceIo.Supported) return;
        try
        {
            var data = await _runtime.Bridge.CallAsync("sound.list", null, TimeSpan.FromSeconds(20)).ConfigureAwait(false);
            if (data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("sounds", out var sounds) && sounds.ValueKind == System.Text.Json.JsonValueKind.Array)
            {
                foreach (var item in sounds.EnumerateArray())
                {
                    if (item.ValueKind != System.Text.Json.JsonValueKind.Object) continue;
                    string name = item.TryGetProperty("name", out var n) && n.ValueKind == System.Text.Json.JsonValueKind.String ? n.GetString() ?? "" : "";
                    string path = item.TryGetProperty("path", out var p) && p.ValueKind == System.Text.Json.JsonValueKind.String ? p.GetString() ?? "" : "";
                    if (name.Length > 0 && path.Length > 0) _paths[name] = path;
                }
                _loaded = true;
            }
        }
        catch { /* sounds are optional; the cockpit still works without them */ }
    }

    public bool Loaded => _loaded;

    public void Play(string name)
    {
        if (!_runtime.Features.IsEnabled("F2")) return;
        if (_paths.TryGetValue(name, out var path)) VoiceIo.PlayWav(path);
    }
}
