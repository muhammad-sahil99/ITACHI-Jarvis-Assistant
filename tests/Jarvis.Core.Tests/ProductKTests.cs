using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

public class ProductKTests
{
    private static FeatureFlags Flags(params string[] disabled)
    {
        var map = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase)
        {
            ["K1"] = true, ["K2"] = true, ["K3"] = true, ["K4"] = true, ["K5"] = true, ["K6"] = true,
            ["K7"] = true, ["K8"] = true, ["K9"] = true, ["K10"] = true, ["K11"] = true, ["K12"] = true,
            ["K13"] = true, ["K14"] = true,
        };
        foreach (string id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static AgentTurnContext ChefContext() => new(
        new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)),
        null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    [Fact]
    public void K_group_switches_default_on_and_only_j2_j3_stay_off()
    {
        var defaults = new FeatureFlags();
        foreach (string id in new[] { "K1", "K2", "K3", "K4", "K5", "K6", "K7", "K8", "K9", "K10", "K11", "K12", "K13", "K14" })
            Assert.True(defaults.IsEnabled(id), id);
        foreach (string id in new[] { "J2", "J3" })
            Assert.False(defaults.IsEnabled(id), id);
        // An explicit switch map still wins (kill switch).
        Assert.False(Flags("K1").IsEnabled("K1"));
    }

    [Fact]
    public void K1_command_catalog_covers_real_sections_and_maps_to_the_app_buttons()
    {
        var all = CommandCatalog.All();
        var navigate = all.Where(c => c.Kind == PaletteActionKind.Navigate).ToList();
        Assert.Equal(CommandCatalog.Sections.Count, navigate.Count);
        Assert.All(navigate, c => Assert.Contains(c.Argument, CommandCatalog.Sections));
        // The app left rail must have a button for every section the palette can open.
        string mainForm = File.ReadAllText(Path.Combine(TestWorkspace.RepoRoot, "src", "Jarvis.App", "MainForm.cs"));
        foreach (string section in CommandCatalog.Sections)
            Assert.Contains("(\"" + section + "\",", mainForm);
        Assert.Contains(all, c => c.Id == "action.stop" && c.Kind == PaletteActionKind.Stop);
        Assert.Contains(all, c => c.Id == "action.resume" && c.Kind == PaletteActionKind.Resume);
        Assert.Contains(all, c => c.Id == "briefing.morning" && c.Argument == "morning");
        Assert.Contains(all, c => c.Id == "briefing.evening" && c.Argument == "evening");
        Assert.Contains(all, c => c.Id == "health.scan" && c.Kind == PaletteActionKind.HealthScan);
        Assert.Contains(all, c => c.Id == "phone.start" && c.Kind == PaletteActionKind.PhoneStart);
        Assert.Contains(all, c => c.Id == "phone.stop" && c.Kind == PaletteActionKind.PhoneStop);
        // A global hotkey and the palette form are wired in the app.
        Assert.Contains("PALETTE_HOTKEY_ID", mainForm);
        Assert.Contains("MOD_CONTROL | MOD_SHIFT", mainForm);
        Assert.Contains("OpenCommandPalette", mainForm);
        string form = File.ReadAllText(Path.Combine(TestWorkspace.RepoRoot, "src", "Jarvis.App", "Views", "CommandPalette.cs"));
        Assert.Contains("CommandCatalog.Filter", form);
    }

    [Fact]
    public void K1_filter_matches_title_hint_and_keywords_case_insensitively()
    {
        var all = CommandCatalog.Filter("");
        Assert.True(all.Count > 10);
        Assert.Equal("open.chat", all[0].Id);
        var brief = CommandCatalog.Filter("BRIEF");
        Assert.Equal(new[] { "briefing.morning", "briefing.evening" }, brief.Select(c => c.Id).ToArray());
        var stop = CommandCatalog.Filter("kill");
        Assert.Contains(stop, c => c.Id == "action.stop");
        var multi = CommandCatalog.Filter("open hardware");
        Assert.Equal("open.hardware", Assert.Single(multi).Id);
        Assert.Empty(CommandCatalog.Filter("zzzz-not-a-command"));
        Assert.Empty(CommandCatalog.Filter("briefing stop")); // every word must match
        Assert.Equal(3, CommandCatalog.Filter("", 3).Count());
        Assert.Equal(1, CommandCatalog.Filter("", 0).Count); // clamped to the smallest allowed limit
        Assert.True(CommandCatalog.Filter("open", 50).Count <= 50);
    }

    [Fact]
    public void K4_and_K10_guide_lines_appear_only_when_their_switch_is_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags()).Select(m => m.Content));
        Assert.Contains("scheduler.due", on);
        Assert.Contains("phone.note", on);
        string off = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags("K4", "K10")).Select(m => m.Content));
        Assert.DoesNotContain("scheduler.due", off);
        Assert.DoesNotContain("phone.note", off);
    }

    [Fact]
    public void K13_and_K14_guide_lines_appear_only_when_their_switch_is_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags()).Select(m => m.Content));
        Assert.Contains("desktop.bg_click", on);
        Assert.Contains("desktop.bg_type", on);
        Assert.Contains("voice.listen_local", on);
        string off = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags("K13", "K14")).Select(m => m.Content));
        Assert.DoesNotContain("desktop.bg_click", off);
        Assert.DoesNotContain("voice.listen_local", off);
    }
}
