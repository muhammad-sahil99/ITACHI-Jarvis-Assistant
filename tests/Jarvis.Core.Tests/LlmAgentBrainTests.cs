using System.Text.Json;
using System.Text.RegularExpressions;
using Jarvis.Core.Agents;
using Jarvis.Core.Bridge;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Checks the tool guide sent to the model against the real sidecar tool catalog.</summary>
public class LlmAgentBrainTests
{
    private static AgentTurnContext ChefContext() => new(
        new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)),
        null, null, null, false,
        Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    private static BridgeClient StartSidecar(string home)
    {
        var options = new BridgeOptions
        {
            FileName = "python3",
            Arguments = "-m jarvis_ai.sidecar",
            WorkingDirectory = TestWorkspace.RepoRoot,
            Environment = new Dictionary<string, string?>
            {
                ["PYTHONPATH"] = Path.Combine(TestWorkspace.RepoRoot, "python"),
                ["JARVIS_HOME"] = home,
                ["PYTHONDONTWRITEBYTECODE"] = "1",
                ["PYTHONUNBUFFERED"] = "1",
            },
        };
        return BridgeClient.Start(options);
    }

    private static HashSet<string> Catalog(BridgeClient bridge, System.Text.Json.JsonElement tools)
    {
        var allowed = new HashSet<string>(StringComparer.Ordinal);
        foreach (var group in new[] { "browser", "desktop", "terminal", "file", "office", "ai", "web", "skills", "memory", "ui", "hardware" })
            foreach (var item in tools.GetProperty(group).EnumerateArray())
                allowed.Add(item.GetString()!);
        foreach (var connector in tools.GetProperty("connectors").EnumerateObject())
            foreach (var action in connector.Value.EnumerateArray())
                allowed.Add(action.GetString()!);
        return allowed;
    }

    [Fact]
    public async Task Tool_guide_names_only_real_sidecar_tools()
    {
        string home = TestWorkspace.TempDir("tool-guide");
        await using var bridge = StartSidecar(home);
        await bridge.InitializeAsync();

        var tools = await bridge.CallAsync("tools.list");
        var allowed = Catalog(bridge, tools);
        Assert.Contains("browser.open_tab", allowed);
        Assert.Contains("desktop.focus", allowed);
        Assert.Contains("connector.whatsapp.hang_up", allowed);

        var messages = LlmAgentBrain.BuildMessages(ChefContext());
        string guide = messages[0].Content;
        var named = Regex.Matches(guide, @"\b(?:browser|desktop|memory|terminal|file|office|ai|web|skill|ui|holo|hardware)\.[a-z_]+|\bconnector\.[a-z_]+\.[a-z_]+")
            .Select(m => m.Value).Distinct().OrderBy(n => n).ToList();

        Assert.NotEmpty(named);
        Assert.Contains("browser.open_tab", named);
        Assert.Contains("desktop.focus", named);
        Assert.Contains("connector.whatsapp.hang_up", named);
        Assert.Contains("memory.remember", named);
        // Names the old prompt used that never existed must not come back.
        Assert.DoesNotContain("browser.snapshot", named);
        Assert.DoesNotContain("browser.wait_for", named);
        Assert.DoesNotContain("browser.find", named);
        Assert.Contains("desktop.list_windows", named);
        Assert.Contains("terminal.run", named);
        Assert.Contains("file.delete", named);
        Assert.Contains("office.word", named);
        Assert.Contains("ai.vision", named);
        Assert.Contains("skill.run", named);
        Assert.Contains("skill.record", named);
        Assert.Contains("skill.list", named);
        Assert.Contains("web.search", named);
        Assert.Contains("web.fetch", named);
        Assert.Contains("ui.open", named);
        Assert.Contains("holo.show", named);
        Assert.Contains("hardware.status", named);
        Assert.DoesNotContain("desktop.focus_window", named);
        Assert.DoesNotContain("connector.whatsapp.search_chat", named);
        Assert.DoesNotContain("connector.whatsapp.start_call", named);
        Assert.DoesNotContain("connector.whatsapp.end_call", named);

        var missing = named.Where(n => !allowed.Contains(n)).ToList();
        Assert.True(missing.Count == 0, "The agent tool guide names tools that the sidecar does not provide: " + string.Join(", ", missing));

        // Switch store and data version are reachable over the bridge.
        var features = await bridge.CallAsync("features.get");
        Assert.Equal(1, features.GetProperty("version").GetInt32());
        Assert.True(features.GetProperty("features").GetProperty("B4").GetBoolean()); // B group built
        Assert.True(features.GetProperty("features").GetProperty("A4").GetBoolean()); // A group built
        Assert.True(features.GetProperty("features").GetProperty("A7").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("E2").GetBoolean()); // E group built
        Assert.True(features.GetProperty("features").GetProperty("C1").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("C2").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("C3").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("C6").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("D4").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("F3").GetBoolean()); // F group built
        Assert.True(features.GetProperty("features").GetProperty("I1").GetBoolean()); // I group built
        Assert.True(features.GetProperty("features").GetProperty("I2").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("J4").GetBoolean()); // J group built (J4, J5, J6)
        Assert.True(features.GetProperty("features").GetProperty("J5").GetBoolean());
        Assert.True(features.GetProperty("features").GetProperty("J6").GetBoolean());
        // I1/I2: the real hardware route answers with this machine's readings and rule state.
        var hardware = await bridge.CallAsync("hardware.status");
        Assert.True(hardware.GetProperty("ok").GetBoolean());
        Assert.False(string.IsNullOrWhiteSpace(hardware.GetProperty("platform").GetString()));
        Assert.True(hardware.GetProperty("resources").GetProperty("cpu_count").GetInt32() >= 1);
        Assert.True(hardware.GetProperty("resources").GetProperty("memory").GetProperty("total_gb").GetDouble() > 0);
        Assert.True(hardware.GetProperty("resources").GetProperty("disks").GetArrayLength() >= 1);
        Assert.Equal(JsonValueKind.Array, hardware.GetProperty("alerts").ValueKind);
        Assert.True(hardware.GetProperty("rules_enabled").GetBoolean());
        Assert.Contains("hardware.status", tools.GetProperty("hardware").EnumerateArray().Select(x => x.GetString()));
        var info = await bridge.CallAsync("system.info");
        Assert.Equal(2, info.GetProperty("data_version").GetInt32());
        var vault = await bridge.CallAsync("vault.status");
        Assert.True(vault.GetProperty("enabled").GetBoolean());
        Assert.Equal(0, vault.GetProperty("entries").GetInt32());
        Assert.Equal("", vault.GetProperty("error").GetString());
    }
}
