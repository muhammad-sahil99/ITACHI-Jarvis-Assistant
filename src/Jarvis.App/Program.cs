using System.Text.Json;
using Jarvis.App.Ui;
using Jarvis.App.Views;

namespace Jarvis.App;

internal static class Program
{
    [STAThread]
    private static void Main()
    {
        Application.SetHighDpiMode(HighDpiMode.PerMonitorV2);
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);

        AppRuntime? runtime = null;
        try
        {
            runtime = AppRuntime.Start();
            if (runtime.Features.IsEnabled("J4") && !EnsureConsent(runtime)) return;
            // H7: when the app lock is on, the password (or recovery code) is checked before the cockpit opens.
            if (runtime.Features.IsEnabled("H7") && !EnsureUnlocked(runtime)) return;
            using var form = new MainForm(runtime);
            Application.Run(form);
        }
        catch (Exception e)
        {
            MessageBox.Show(
                "JARVIS could not start.\n\n" + e.Message + "\n\nCheck that the bundled Python runtime is present (see windows\\INSTALL.md) and that %LOCALAPPDATA%\\Jarvis\\logs is writable.",
                "JARVIS — startup problem", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
        finally
        {
            if (runtime is not null) { try { runtime.DisposeAsync().AsTask().GetAwaiter().GetResult(); } catch { } }
        }
    }

    /// <summary>
    /// J4: before the main window opens, the user must accept the current policy version.
    /// The decision is read back from the sidecar; a failed save does not start JARVIS.
    /// Returns false when the user quits or consent was not saved.
    /// </summary>
    private static bool EnsureConsent(AppRuntime runtime)
    {
        var status = runtime.Bridge.CallAsync("privacy.status", null, TimeSpan.FromSeconds(10)).GetAwaiter().GetResult();
        if (status.ValueKind == JsonValueKind.Object && status.TryGetProperty("current", out var cur) && cur.ValueKind == JsonValueKind.True) return true;
        string version = status.ValueKind == JsonValueKind.Object && status.TryGetProperty("policy_version", out var pv) && pv.ValueKind == JsonValueKind.String ? pv.GetString() ?? "1" : "1";
        string privacy = ReadDocument("PRIVACY.md");
        string terms = ReadDocument("TERMS.md");
        if (!ConsentDialog.Ask(version, privacy, terms)) return false;
        runtime.Bridge.CallAsync("privacy.accept", new Dictionary<string, object?> { ["name"] = Environment.UserName }, TimeSpan.FromSeconds(10)).GetAwaiter().GetResult();
        var back = runtime.Bridge.CallAsync("privacy.status", null, TimeSpan.FromSeconds(10)).GetAwaiter().GetResult();
        bool saved = back.ValueKind == JsonValueKind.Object && back.TryGetProperty("current", out var ok) && ok.ValueKind == JsonValueKind.True;
        if (!saved) MessageBox.Show("JARVIS could not save your consent record. Check that %LOCALAPPDATA%\\Jarvis is writable, then start JARVIS again.", "JARVIS — consent not saved", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        return saved;
    }

    /// <summary>
    /// H7: read the lock state from the sidecar. An enabled lock must be unlocked here.
    /// A damaged lock file stops startup; the message tells the user how to reset it.
    /// </summary>
    private static bool EnsureUnlocked(AppRuntime runtime)
    {
        JsonElement status;
        try
        {
            status = runtime.Bridge.CallAsync("lock.status", null, TimeSpan.FromSeconds(10)).GetAwaiter().GetResult();
        }
        catch (Exception e)
        {
            MessageBox.Show("JARVIS could not read the app lock: " + e.Message + "\r\n\r\nTo reset a damaged lock, close JARVIS and move lock.json out of the JARVIS home folder.", "JARVIS — app lock", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return false;
        }
        if (status.ValueKind != JsonValueKind.Object) return true;
        bool configured = status.TryGetProperty("configured", out var c) && c.ValueKind == JsonValueKind.True;
        bool enabled = status.TryGetProperty("enabled", out var e2) && e2.ValueKind == JsonValueKind.True;
        if (!configured || !enabled) return true;
        return LockDialog.Unlock(runtime);
    }

    private static string ReadDocument(string name)
    {
        foreach (var dir in new[] { AppContext.BaseDirectory, Path.Combine(AppContext.BaseDirectory, "docs"), Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "..", "..", "..", "..", "..")) })
        {
            string path = Path.Combine(dir, name);
            if (File.Exists(path)) return File.ReadAllText(path);
        }
        throw new InvalidOperationException(name + " was not found next to the app or in docs\\. Reinstall JARVIS or run package.ps1 again.");
    }
}
