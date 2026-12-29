using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Group H remainder: H6 privacy guard and H7 app lock wiring in Core and the app source.</summary>
public class ProductHTests
{
    private static AgentTurnContext ChefContext() => new(
        new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)),
        null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    private static FeatureFlags Flags(params string[] disabled)
    {
        var map = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase);
        foreach (string id in new[] { "K1", "K4", "K10", "H6", "H7" }) map[id] = true;
        foreach (string id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static string Read(params string[] parts) => File.ReadAllText(Path.Combine(new[] { TestWorkspace.RepoRoot }.Concat(parts).ToArray()));

    [Fact]
    public void H6_and_H7_default_on_and_only_j2_j3_stay_off()
    {
        var defaults = new FeatureFlags();
        Assert.True(defaults.IsEnabled("H6"));
        Assert.True(defaults.IsEnabled("H7"));
        Assert.False(defaults.IsEnabled("J2"));
        Assert.False(defaults.IsEnabled("J3"));
        Assert.False(Flags("H6").IsEnabled("H6"));
        Assert.False(Flags("H7").IsEnabled("H7"));
    }

    [Fact]
    public void H6_guide_line_names_the_excluded_app_rule_only_when_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags()).Select(m => m.Content));
        Assert.Contains("excluded_app", on);
        string off = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags("H6")).Select(m => m.Content));
        Assert.DoesNotContain("excluded_app", off);
    }

    [Fact]
    public void H6_guard_is_wired_into_the_app_and_the_desktop_driver()
    {
        string main = Read("src", "Jarvis.App", "MainForm.cs");
        Assert.Contains("_inUseLabel", main);
        Assert.Contains("guard.status", main);
        Assert.Contains("guard.indicator", main);
        Assert.Contains("SCREEN + MIC IN USE", main);
        Assert.Contains("ApplyInUse", main);
        string voice = Read("src", "Jarvis.App", "VoiceController.cs");
        Assert.Contains("\"guard.mic\"", voice);
        Assert.Contains("SetMicAsync(true)", voice);
        Assert.Contains("SetMicAsync(false)", voice);
        string desktop = Read("python", "jarvis_ai", "automation", "desktop_win.py");
        Assert.Contains("mask_rects", desktop);
        Assert.Contains("QueryFullProcessImageNameW", desktop);
    }

    [Fact]
    public void H7_lock_dialogs_and_palette_commands_are_wired()
    {
        var all = CommandCatalog.All();
        Assert.Contains(all, c => c.Id == "lock.setup" && c.Kind == PaletteActionKind.LockSetup);
        Assert.Contains(all, c => c.Id == "lock.disable" && c.Kind == PaletteActionKind.LockDisable);
        Assert.Contains(CommandCatalog.Filter("lock password"), c => c.Id == "lock.setup" || c.Id == "lock.disable");
        string main = Read("src", "Jarvis.App", "MainForm.cs");
        Assert.Contains("SetupAppLockAsync", main);
        Assert.Contains("DisableAppLockAsync", main);
        Assert.Contains("\"lock.setup\"", main);
        Assert.Contains("\"lock.disable\"", main);
        string program = Read("src", "Jarvis.App", "Program.cs");
        Assert.Contains("EnsureUnlocked", program);
        Assert.Contains("lock.status", program);
        Assert.Contains("LockDialog.Unlock", program);
        string dialog = Read("src", "Jarvis.App", "Views", "LockDialog.cs");
        Assert.Contains("lock.unlock", dialog);
        Assert.Contains("lock.recover", dialog);
        Assert.Contains("AskNewPassword", dialog);
        Assert.Contains("shown once", dialog);
        string lockPy = Read("python", "jarvis_ai", "lock.py");
        Assert.Contains("pbkdf2_hmac", lockPy);
        Assert.Contains("_salted", lockPy);
        Assert.Contains("_new_recovery_code", lockPy);
        Assert.Contains("ATTEMPTS_BEFORE_PAUSE", lockPy);
    }
}
