using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Group F host checks: F3/F4 tool guide, risk classes, permission store and the approval guard.</summary>
public class VoiceUiTests
{
    private sealed class ScriptedApproval : IApprovalPolicy
    {
        private readonly bool _answer;
        public List<PlannedAction> Seen { get; } = new();
        public ScriptedApproval(bool answer) { _answer = answer; }
        public Task<bool> ApproveAsync(PlannedAction action, string agent, CancellationToken ct = default)
        {
            lock (Seen) Seen.Add(action);
            return Task.FromResult(_answer);
        }
    }

    private static FeatureFlags Flags(params string[] disabled)
    {
        var map = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase)
        {
            ["H1"] = true, ["H2"] = true, ["H3"] = true, ["H4"] = true, ["H5"] = true,
            ["A1"] = true, ["A2"] = true, ["A3"] = true, ["A4"] = true, ["A5"] = true, ["A6"] = true, ["A7"] = true, ["A8"] = true,
            ["B1"] = true, ["B2"] = true, ["B3"] = true, ["B4"] = true, ["B5"] = true, ["B6"] = true, ["B7"] = true,
            ["C1"] = true, ["C2"] = true, ["C3"] = true, ["C4"] = true, ["C5"] = true, ["C6"] = true,
            ["D1"] = true, ["D2"] = true, ["D3"] = true, ["D4"] = true,
            ["E1"] = true, ["E2"] = true, ["E3"] = true, ["E4"] = true, ["E5"] = true, ["E6"] = true,
            ["F1"] = true, ["F2"] = true, ["F3"] = true, ["F4"] = true,
        };
        foreach (var id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static AgentTurnContext ChefContext() => new(
        new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)),
        null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    // ---------- switches ----------

    [Fact]
    public void F_switches_are_on_by_default_and_can_be_turned_off()
    {
        var flags = new FeatureFlags();
        Assert.True(flags.IsEnabled("F1"));
        Assert.True(flags.IsEnabled("F2"));
        Assert.True(flags.IsEnabled("F3"));
        Assert.True(flags.IsEnabled("F4"));
        Assert.True(flags.IsEnabled("G1"));
        Assert.True(flags.IsEnabled("G4"));
        Assert.False(Flags("F3").IsEnabled("F3"));
        Assert.False(Flags("F4").IsEnabled("F4"));
    }

    // ---------- F3/F4 tool guide ----------

    [Fact]
    public void Guide_names_holo_and_ui_tools_only_when_their_switches_are_on()
    {
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags()).Select(m => m.Content));
        Assert.Contains("holo.show", on);
        Assert.Contains("ui.open", on);
        Assert.Contains("sandbox", on);

        string off = string.Join("\n", LlmAgentBrain.BuildMessages(ChefContext(), Flags("F3", "F4")).Select(m => m.Content));
        Assert.DoesNotContain("holo.show", off);
        Assert.DoesNotContain("ui.open", off);
        Assert.Contains("browser.open_tab", off); // base tools stay
    }

    // ---------- H3 risk classes ----------

    [Theory]
    [InlineData("ui.open", "read")]
    [InlineData("holo.show", "read")]
    [InlineData("permission.change", "confirm")]
    public void F_risk_classifier_covers_new_methods(string method, string expected)
    {
        var (risk, _) = RiskClassifier.ClassifyFor(method, "chat", new Dictionary<string, object?>());
        Assert.Equal(expected, risk);
    }

    [Fact]
    public void F_holo_and_ui_actions_never_need_approval_but_permission_changes_always_do()
    {
        Assert.False(ApprovalBroker.NeedsApproval(RiskClassifier.ClassifyFor("holo.show", "Plan", null).Risk));
        Assert.False(ApprovalBroker.NeedsApproval(RiskClassifier.ClassifyFor("ui.open", "usage", null).Risk));
        Assert.True(ApprovalBroker.NeedsApproval(RiskClassifier.ClassifyFor("permission.change", "comms", null).Risk));
    }

    // ---------- F4 permission store and approval guard ----------

    [Fact]
    public void F_role_permission_store_saves_loads_and_rejects_bad_values()
    {
        string path = Path.Combine(TestWorkspace.TempDir("permissions"), "permissions.json");
        var store = new RolePermissionStore(path);
        Assert.Equal(AgentRoster.PermissionsFor(AgentRoles.Comms).AllowedTools, store.EffectiveFor(AgentRoles.Comms).AllowedTools);

        var narrowed = new AgentPermissions(new[] { "web.*", "file.read" }, 4, 60, 0);
        store.Set(AgentRoles.Researcher, narrowed);
        Assert.True(File.Exists(path));
        Assert.DoesNotContain("connector.*", File.ReadAllText(path));
        // A new store reads the same file; the override applies to that role only.
        var again = new RolePermissionStore(path);
        Assert.Equal(new[] { "web.*", "file.read" }, again.EffectiveFor(AgentRoles.Researcher).AllowedTools);
        Assert.Equal(4, again.EffectiveFor(AgentRoles.Researcher).MaxActionsPerTurn);
        Assert.Equal(AgentRoster.PermissionsFor(AgentRoles.Comms).MaxActionsPerTurn, again.EffectiveFor(AgentRoles.Comms).MaxActionsPerTurn);
        Assert.True(again.Reset(AgentRoles.Researcher));
        Assert.Equal(AgentRoster.PermissionsFor(AgentRoles.Researcher).MaxActionsPerTurn, new RolePermissionStore(path).EffectiveFor(AgentRoles.Researcher).MaxActionsPerTurn);

        Assert.Throws<PermissionError>(() => store.Set(AgentRoles.Comms, new AgentPermissions(Array.Empty<string>(), 5, 60, 0)));
        Assert.Throws<PermissionError>(() => store.Set(AgentRoles.Comms, new AgentPermissions(new[] { "connector.*" }, 0, 60, 0)));
        Assert.Throws<PermissionError>(() => store.Set(AgentRoles.Comms, new AgentPermissions(new[] { "bad tool!" }, 5, 60, 0)));
        Assert.Throws<PermissionError>(() => store.Set("not_a_role", new AgentPermissions(new[] { "web.*" }, 5, 60, 0)));
        File.WriteAllText(path, "{not json");
        Assert.Equal(AgentRoster.PermissionsFor(AgentRoles.Comms).MaxActionsPerTurn, new RolePermissionStore(path).EffectiveFor(AgentRoles.Comms).MaxActionsPerTurn);
    }

    [Fact]
    public async Task F_permission_change_needs_its_own_approval_and_is_refused_without_one()
    {
        string path = Path.Combine(TestWorkspace.TempDir("perm-guard"), "permissions.json");
        var store = new RolePermissionStore(path);
        var after = new AgentPermissions(new[] { "connector.*", "browser.*", "web.fetch", "memory.*", "skill.*" }, 12, 180, 0);

        // Refused: nothing is saved.
        var refuse = new ScriptedApproval(false);
        Assert.False(await PermissionGuard.ConfirmAsync(store, AgentRoles.Comms, after, refuse, "Control Center"));
        Assert.Equal(AgentRoster.PermissionsFor(AgentRoles.Comms).MaxActionsPerTurn, store.EffectiveFor(AgentRoles.Comms).MaxActionsPerTurn);
        var seen = Assert.Single(refuse.Seen);
        Assert.Equal("permission.change", seen.Method);
        Assert.Equal(AgentRoles.Comms, seen.Target);
        Assert.Equal("confirm", seen.Risk);
        Assert.True(ApprovalBroker.NeedsApproval(seen.Risk));

        // Approved: saved and visible to a fresh store.
        var allow = new ScriptedApproval(true);
        Assert.True(await PermissionGuard.ConfirmAsync(store, AgentRoles.Comms, after, allow, "Control Center"));
        Assert.Equal(12, store.EffectiveFor(AgentRoles.Comms).MaxActionsPerTurn);
        Assert.True(store.EffectiveFor(AgentRoles.Comms).Allows("web.fetch"));
        Assert.Contains("web.fetch", PermissionGuard.AddedTools(AgentRoster.PermissionsFor(AgentRoles.Comms), after));
        Assert.True(PermissionGuard.Widens(AgentRoster.PermissionsFor(AgentRoles.Comms), after));

        // Real broker with no UI listening: refused, so the change never lands.
        var broker = new ApprovalBroker();
        var wider = new AgentPermissions(new[] { "*" }, 12, 180, 0);
        Assert.False(await PermissionGuard.ConfirmAsync(store, AgentRoles.Comms, wider, broker, "Control Center"));
        Assert.False(store.EffectiveFor(AgentRoles.Comms).Allows("*"));
    }

    [Fact]
    public void F_saved_permissions_reach_the_prompt_and_the_role_check()
    {
        string path = Path.Combine(TestWorkspace.TempDir("perm-live"), "permissions.json");
        var store = new RolePermissionStore(path);
        var custom = new AgentPermissions(new[] { "web.fetch" }, 3, 30, 0);
        store.Set(AgentRoles.Comms, custom);

        var commsContext = new AgentTurnContext(
            new AgentProfile("Relay", AgentRoles.Comms, AgentRoster.InstructionsFor(AgentRoles.Comms)),
            null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());
        string prompt = string.Join("\n", LlmAgentBrain.BuildMessages(commsContext, Flags(), role => store.EffectiveFor(role)).Select(m => m.Content));
        Assert.Contains("up to 3 actions and 30 seconds per turn", prompt);

        var comms = AgentRoster.PermissionsFor(AgentRoles.Comms);
        Assert.True(comms.Allows("connector.*"));
        Assert.False(store.EffectiveFor(AgentRoles.Comms).Allows("connector.*"));
        Assert.True(store.EffectiveFor(AgentRoles.Comms).Allows("web.fetch"));
    }
}
