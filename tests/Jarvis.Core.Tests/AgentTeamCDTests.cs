using System.Collections.Concurrent;
using System.Text.Json;
using Jarvis.Core.Actions;
using Jarvis.Core.Agents;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;

namespace Jarvis.Core.Tests;

/// <summary>Group C (agents) and D (models) host checks: role limits, ranks, task dependencies, web tools, model routing.</summary>
public class AgentTeamCDTests
{
    private sealed class RouterBrain : IAgentBrain
    {
        private readonly Dictionary<string, Func<AgentTurnContext, AgentDecision>> _handlers = new(StringComparer.OrdinalIgnoreCase);
        public RouterBrain On(string name, Func<AgentTurnContext, AgentDecision> handler) { _handlers[name] = handler; return this; }
        public Task<AgentDecision> DecideAsync(AgentTurnContext context, CancellationToken ct = default)
        {
            if (!_handlers.TryGetValue(context.Profile.Name, out var handler))
                throw new InvalidOperationException("No scripted decision for " + context.Profile.Name);
            return Task.FromResult(handler(context));
        }
    }

    private sealed class RecordingGateway : IActionGateway
    {
        public ConcurrentQueue<string> Executed { get; } = new();
        public Func<PlannedAction, ActionResult> Execute { get; set; } = _ => new ActionResult(true, "executed");
        public Func<PlannedAction, ActionResult, VerificationResult> Verify { get; set; } = (_, _) => new VerificationResult(true, "read-back confirmed");
        public Task<ActionResult> ExecuteAsync(PlannedAction action, CancellationToken ct = default) { Executed.Enqueue(action.Method); return Task.FromResult(Execute(action)); }
        public Task<VerificationResult> VerifyAsync(PlannedAction action, ActionResult execution, CancellationToken ct = default) => Task.FromResult(Verify(action, execution));
    }

    private sealed class RecordingChat : IAiChat, IPurposeAwareChat
    {
        public List<string?> Purposes { get; } = new();
        public Task<string> ChatAsync(IReadOnlyList<AiChatMessage> messages, string? model = null, string? provider = null, CancellationToken ct = default)
        {
            Purposes.Add(null);
            return Task.FromResult("{\"say\":\"ok\"}");
        }
        public Task<string> ChatAsync(IReadOnlyList<AiChatMessage> messages, string? model, string? provider, string? purpose, CancellationToken ct = default)
        {
            Purposes.Add(purpose);
            return Task.FromResult("{\"say\":\"ok\"}");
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
            ["F1"] = true, ["F2"] = true, ["F4"] = true, ["G1"] = true, ["G2"] = true, ["G3"] = true, ["G4"] = true,
            ["H8"] = true, ["J1"] = true, ["K2"] = true, ["K11"] = true, ["K12"] = true,
        };
        foreach (var id in disabled) map[id] = false;
        return new FeatureFlags(map);
    }

    private static AgentTurnContext Context(AgentProfile profile) => new(
        profile, null, null, null, false, Array.Empty<AgentMessage>(), Array.Empty<MemoryEntry>(), Array.Empty<ShortTermEntry>(), Array.Empty<string>());

    private static string Summary(AgentMessage message)
    {
        if (message.Payload.ValueKind == JsonValueKind.Object && message.Payload.TryGetProperty("summary", out var s) && s.ValueKind == JsonValueKind.String) return s.GetString() ?? "";
        if (message.Payload.ValueKind == JsonValueKind.Object && message.Payload.TryGetProperty("result", out var r) && r.ValueKind == JsonValueKind.String) return r.GetString() ?? "";
        return message.Payload.ToString();
    }

    private static PlannedAction Read(string path) => new()
    {
        Method = "file.read", Target = path, Args = new() { ["path"] = path }, Expect = new() { ["read_back"] = true }, Risk = "read",
    };

    // ---------- C2: role permissions, limits and ranks ----------

    [Fact]
    public async Task C2_role_permissions_stop_a_tool_outside_the_role()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("c2-perm"));
        var gateway = new RecordingGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var chefFinal = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        var brain = new RouterBrain()
            .On("Chef", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "result"))
                    return new AgentDecision { Done = true, Final = "Team result: " + string.Join(" | ", ctx.Inbox.Where(m => m.Kind == "result").Select(Summary)) };
                if (ctx.Inbox.Any(m => m.Kind == "user.message"))
                    return new AgentDecision
                    {
                        Say = "On it.",
                        FormTeam = new TeamPlan
                        {
                            Goal = "Save a note", Leader = "Maya",
                            Members =
                            {
                                new TeamMemberPlan { Name = "Maya", Role = AgentRoles.TeamLeader, Task = "Lead" },
                                new TeamMemberPlan { Name = "Leo", Role = AgentRoles.BrowserPilot, Task = "Write the note" },
                            },
                        },
                    };
                return new AgentDecision { Say = "Standing by." };
            })
            .On("Maya", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.assign"))
                    return new AgentDecision { Delegations = { new Delegation { To = "Leo", Title = "Write note", Goal = "Write C:\\temp\\note.txt" } } };
                if (ctx.Inbox.Any(m => m.Kind == "task.update"))
                    return new AgentDecision { Done = true, Final = "Leo reported: " + Summary(ctx.Inbox.First(m => m.Kind == "task.update")) };
                return new AgentDecision { Say = "Waiting." };
            })
            .On("Leo", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.assign"))
                    return new AgentDecision
                    {
                        Actions = { new PlannedAction { Method = "file.write", Target = "note.txt", Args = new() { ["path"] = "C:\\temp\\note.txt", ["content"] = "hi" }, Expect = new() { ["exists"] = true }, Risk = "write" } },
                        Done = true, Final = "Wrote it.",
                    };
                return new AgentDecision { Say = "Waiting." };
            });

        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags());
        system.UserFacing += text => { if (text.StartsWith("Team result:")) chefFinal.TrySetResult(text); };

        Assert.Equal("On it.", await system.AskChefAsync("Save a note").WaitAsync(TimeSpan.FromSeconds(5)));
        string final = await chefFinal.Task.WaitAsync(TimeSpan.FromSeconds(10));

        Assert.Contains("not permitted for role browser_pilot", final);
        Assert.Empty(gateway.Executed.ToArray());
        var leo = system.InspectAgent("Leo");
        Assert.Contains("not permitted", leo.LastVerifiedResult);
        Assert.Equal("specialist", leo.Rank);
        var team = Assert.Single(system.GetTeams());
        await TestWorkspace.WaitUntilAsync(() => team.Tasks.Any(t => t.Title == "Write note" && t.Status == TeamTaskStatus.Blocked), "task blocked");
        string result;
        lock (team.SyncRoot) result = team.Tasks.Single(t => t.Title == "Write note").Result ?? "";
        Assert.Contains("not permitted", result);
    }

    [Fact]
    public async Task C2_action_limit_stops_the_turn_after_the_allowed_actions()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("c2-actions"));
        var gateway = new RecordingGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var limits = new Dictionary<string, AgentPermissions>(StringComparer.OrdinalIgnoreCase) { ["Nova"] = new(new[] { "*" }, 1, 60, 0) };
        var spoke = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        var brain = new RouterBrain()
            .On("Chef", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.update")) return new AgentDecision { Done = true, Final = "Stopped: " + Summary(ctx.Inbox.First(m => m.Kind == "task.update")) };
                return new AgentDecision { Say = "Doing it.", Delegations = { new Delegation { To = "Nova", Title = "Read files", Goal = "Read two files." } } };
            })
            .On("Nova", _ => new AgentDecision { Actions = { Read("C:\\one.txt"), Read("C:\\two.txt") }, Done = true, Final = "Read both." });

        await using var system = new AgentTeamSystem(brain, harness, memory, permissions: limits, features: Flags());
        system.UserFacing += text => { if (text.StartsWith("Stopped:")) spoke.TrySetResult(text); };

        Assert.Equal("Doing it.", await system.AskChefAsync("Read two files").WaitAsync(TimeSpan.FromSeconds(5)));
        string final = await spoke.Task.WaitAsync(TimeSpan.FromSeconds(10));

        Assert.Single(gateway.Executed);
        Assert.Contains("action limit reached (1 actions)", final);
        Assert.Contains("action limit", system.InspectAgent("Nova").LastVerifiedResult);
    }

    [Fact]
    public async Task C2_token_limit_stops_the_turn_before_the_actions_run()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("c2-tokens"));
        var gateway = new RecordingGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var limits = new Dictionary<string, AgentPermissions>(StringComparer.OrdinalIgnoreCase) { ["Nova"] = new(new[] { "*" }, 5, 60, 1) };
        var spoke = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        var brain = new RouterBrain()
            .On("Chef", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.update")) return new AgentDecision { Done = true, Final = "Stopped: " + Summary(ctx.Inbox.First(m => m.Kind == "task.update")) };
                return new AgentDecision { Say = "Doing it.", Delegations = { new Delegation { To = "Nova", Title = "Read file", Goal = "Read the file." } } };
            })
            .On("Nova", _ => new AgentDecision { Actions = { Read("C:\\one.txt") }, Done = true, Final = "Read it." });

        await using var system = new AgentTeamSystem(brain, harness, memory, permissions: limits, features: Flags());
        system.UserFacing += text => { if (text.StartsWith("Stopped:")) spoke.TrySetResult(text); };

        Assert.Equal("Doing it.", await system.AskChefAsync("Read one file").WaitAsync(TimeSpan.FromSeconds(5)));
        string final = await spoke.Task.WaitAsync(TimeSpan.FromSeconds(10));

        Assert.Empty(gateway.Executed.ToArray());
        Assert.Contains("token limit reached (1 tokens)", final);
    }

    [Fact]
    public async Task C2_worker_cannot_assign_work_to_a_higher_rank_agent()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("c2-rank"));
        var gateway = new RecordingGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var brain = new RouterBrain()
            .On("Chef", _ => new AgentDecision { Say = "Delegating.", Delegations = { new Delegation { To = "Nova", Title = "Plan", Goal = "Split the work." } } })
            .On("Nova", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.assign"))
                    return new AgentDecision { Delegations = { new Delegation { To = "Atlas", Title = "Research", Goal = "Find the facts." } } };
                return new AgentDecision { Done = true, Final = "Done." };
            })
            .On("Atlas", _ => new AgentDecision { Say = "Should never be called by Nova." });

        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags());
        Assert.Equal("Delegating.", await system.AskChefAsync("Split the work").WaitAsync(TimeSpan.FromSeconds(5)));
        await TestWorkspace.WaitUntilAsync(() => system.InspectAgent("Nova").State == "Error", "rank error");
        var nova = system.InspectAgent("Nova");
        Assert.Contains("higher rank", nova.LastVerifiedResult);
        Assert.Equal("worker", nova.Rank);
        Assert.Equal("principal", system.InspectAgent("Chef").Rank);
        Assert.Equal("specialist", system.InspectAgent("Atlas").Rank);
        Assert.NotEqual("Error", system.InspectAgent("Atlas").State);
        Assert.Empty(gateway.Executed.ToArray());
    }

    // ---------- C3: task dependency edges and schedule order ----------

    [Fact]
    public async Task C3_dependent_task_waits_for_its_prerequisite()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("c3-deps"));
        var gateway = new RecordingGateway
        {
            Verify = (a, _) => a.Method == "browser.open_tab"
                ? new VerificationResult(true, "Page read-back confirmed.", JsonSerializer.SerializeToElement(new { tab_id = "tab-1", title = "Example" }))
                : new VerificationResult(true, "Slack accepted the message."),
        };
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var started = new ConcurrentQueue<string>();
        var received = new List<string>();
        var chefFinal = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);

        var brain = new RouterBrain()
            .On("Chef", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "result"))
                    return new AgentDecision { Done = true, Final = "Team result: " + string.Join(" | ", ctx.Inbox.Where(m => m.Kind == "result").Select(Summary)) };
                if (ctx.Inbox.Any(m => m.Kind == "user.message"))
                    return new AgentDecision
                    {
                        Say = "Team is on it.",
                        FormTeam = new TeamPlan
                        {
                            Goal = "Open a page then post the update", Leader = "Maya",
                            Members =
                            {
                                new TeamMemberPlan { Name = "Maya", Role = AgentRoles.TeamLeader, Task = "Lead" },
                                new TeamMemberPlan { Name = "Leo", Role = AgentRoles.BrowserPilot, Task = "Open the page" },
                                new TeamMemberPlan { Name = "Ivy", Role = AgentRoles.Comms, Task = "Post the update" },
                            },
                        },
                    };
                return new AgentDecision { Say = "Standing by." };
            })
            .On("Maya", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.assign"))
                    return new AgentDecision
                    {
                        Delegations =
                        {
                            new Delegation { To = "Leo", Title = "Open page", Goal = "Open Example Domain.", TaskId = "task-a" },
                            new Delegation { To = "Ivy", Title = "Send update", Goal = "Send the update to #ops.", TaskId = "task-b", DependsOn = { "task-a" } },
                        },
                    };
                lock (received)
                {
                    foreach (var result in ctx.Inbox.Where(m => m.Kind == "result")) received.Add(result.From + ": " + Summary(result));
                    if (received.Count >= 2)
                        return new AgentDecision { Done = true, Final = "Combined findings -> " + string.Join(" | ", received) };
                }
                return new AgentDecision { Say = "One result in, waiting for the other." };
            })
            .On("Leo", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.assign"))
                {
                    started.Enqueue("Leo");
                    return new AgentDecision
                    {
                        Actions = { new PlannedAction { Method = "browser.open_tab", Target = "Example Domain", Args = new() { ["url"] = "https://example.com/" }, Expect = new() { ["title_contains"] = "Example Domain" }, Risk = "read" } },
                        Done = true, Final = "Example Domain is open.",
                    };
                }
                return new AgentDecision { Say = "Nothing to do." };
            })
            .On("Ivy", ctx =>
            {
                if (ctx.Inbox.Any(m => m.Kind == "task.assign"))
                {
                    started.Enqueue("Ivy");
                    return new AgentDecision
                    {
                        Actions = { new PlannedAction { Method = "connector.slack.send_message", Target = "#ops", Args = new() { ["channel"] = "#ops", ["text"] = "Launch note is ready." }, Risk = "send" } },
                        Done = true, Final = "Posted the update in #ops.",
                    };
                }
                return new AgentDecision { Say = "Nothing to do." };
            });

        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags());
        system.UserFacing += text => { if (text.StartsWith("Team result:")) chefFinal.TrySetResult(text); };

        Assert.Equal("Team is on it.", await system.AskChefAsync("Open the page and post the update").WaitAsync(TimeSpan.FromSeconds(5)));
        string final = await chefFinal.Task.WaitAsync(TimeSpan.FromSeconds(10));

        Assert.Contains("Leo: Example Domain is open.", final);
        Assert.Contains("Ivy: Posted the update in #ops.", final);
        // The dependent task started only after its prerequisite finished its action.
        Assert.Equal(new[] { "Leo", "Ivy" }, started.ToArray());
        Assert.Equal(new[] { "browser.open_tab", "connector.slack.send_message" }, gateway.Executed.ToArray());

        var team = Assert.Single(system.GetTeams());
        await TestWorkspace.WaitUntilAsync(() => team.Status == "done" && team.Tasks.All(t => t.Status == TeamTaskStatus.Done), "team and tasks done");
        List<TeamTask> tasks;
        lock (team.SyncRoot) tasks = team.Tasks.Select(t => new TeamTask { Id = t.Id, Title = t.Title, Status = t.Status, DependsOn = new List<string>(t.DependsOn) }).ToList();
        var second = tasks.Single(t => t.Id == "task-b");
        Assert.Equal(new[] { "task-a" }, second.DependsOn.ToArray());
        var schedule = system.GetSchedule(team.Id).Select(t => t.Id).ToList();
        Assert.True(schedule.IndexOf("task-a") < schedule.IndexOf("task-b"), "task-b must come after task-a in the schedule");
    }

    [Fact]
    public async Task C3_dependency_cycle_is_rejected()
    {
        var memory = new MemoryStore(TestWorkspace.NewDbPath("c3-cycle"));
        var gateway = new RecordingGateway();
        var harness = new TaskHarness(gateway, new AutoApprovePolicy());
        var brain = new RouterBrain()
            .On("Chef", _ => new AgentDecision
            {
                Say = "Delegating.",
                FormTeam = new TeamPlan
                {
                    Goal = "Create linked tasks", Leader = "Maya",
                    Members =
                    {
                        new TeamMemberPlan { Name = "Maya", Role = AgentRoles.TeamLeader, Task = "Lead" },
                        new TeamMemberPlan { Name = "Pip", Role = AgentRoles.Worker, Task = "First" },
                        new TeamMemberPlan { Name = "Cora", Role = AgentRoles.Worker, Task = "Second" },
                        new TeamMemberPlan { Name = "Dax", Role = AgentRoles.Worker, Task = "Third" },
                    },
                },
            })
            .On("Maya", ctx => ctx.Inbox.Any(m => m.Kind == "task.assign")
                ? new AgentDecision
                {
                    Delegations =
                    {
                        new Delegation { To = "Pip", Title = "First", Goal = "one", TaskId = "t1" },
                        new Delegation { To = "Cora", Title = "Second", Goal = "two", TaskId = "t2", DependsOn = { "t1" } },
                        new Delegation { To = "Dax", Title = "Third", Goal = "three", TaskId = "t3", DependsOn = { "t2" } },
                        new Delegation { To = "Cora", Title = "Second", Goal = "two again", TaskId = "t2", DependsOn = { "t3" } },
                    },
                }
                : new AgentDecision { Done = true, Final = "Done." })
            .On("Pip", _ => new AgentDecision { Say = "Working." })
            .On("Cora", _ => new AgentDecision { Say = "Working." })
            .On("Dax", _ => new AgentDecision { Say = "Working." });

        await using var system = new AgentTeamSystem(brain, harness, memory, features: Flags());
        Assert.Equal("Delegating.", await system.AskChefAsync("Create the tasks").WaitAsync(TimeSpan.FromSeconds(5)));
        await TestWorkspace.WaitUntilAsync(() => system.InspectAgent("Maya").State == "Error", "cycle error");
        Assert.Contains("cycle", system.InspectAgent("Maya").LastVerifiedResult);
        // The dependent tasks never started: only the first (no dependency) was dispatched.
        var team = Assert.Single(system.GetTeams());
        lock (team.SyncRoot)
        {
            Assert.Equal(TeamTaskStatus.InProgress, team.Tasks.Single(t => t.Id == "t1").Status);
            Assert.Equal(TeamTaskStatus.Pending, team.Tasks.Single(t => t.Id == "t2").Status);
            Assert.Equal(TeamTaskStatus.Pending, team.Tasks.Single(t => t.Id == "t3").Status);
        }
        Assert.NotEqual("Error", system.InspectAgent("Cora").State);
        Assert.NotEqual("Error", system.InspectAgent("Dax").State);
        Assert.Empty(gateway.Executed.ToArray());
    }

    // ---------- C6: coder specialist and web guide ----------

    [Fact]
    public void C6_coder_role_is_a_specialist_with_file_and_terminal_tools()
    {
        Assert.Contains(AgentRoles.Coder, AgentRoster.Roles);
        Assert.Equal(AgentRoles.Coder, AgentRoster.RoleForNewAgent("Byte", "coder"));
        Assert.Equal("specialist", AgentRoster.RankName(AgentRoles.Coder));
        var perms = AgentRoster.PermissionsFor(AgentRoles.Coder);
        Assert.True(perms.Allows("file.write"));
        Assert.True(perms.Allows("file.edit"));
        Assert.True(perms.Allows("terminal.run"));
        Assert.True(perms.Allows("web.fetch"));
        Assert.False(perms.Allows("connector.slack.send_message"));
        Assert.Contains("file.*", AgentRoster.InstructionsFor(AgentRoles.Coder));
    }

    // ---------- D4: per-role routing and guide switches ----------

    [Fact]
    public async Task D4_llm_brain_routes_each_role_with_its_own_purpose()
    {
        var chat = new RecordingChat();
        var on = new LlmAgentBrain(chat, features: Flags());
        await on.DecideAsync(Context(new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef))));
        await on.DecideAsync(Context(new AgentProfile("Byte", AgentRoles.Coder, AgentRoster.InstructionsFor(AgentRoles.Coder))));
        Assert.Equal(new[] { "chef", "coder" }, chat.Purposes.ToArray());

        var off = new LlmAgentBrain(chat, features: Flags("D4"));
        await off.DecideAsync(Context(new AgentProfile("Byte", AgentRoles.Coder, AgentRoster.InstructionsFor(AgentRoles.Coder))));
        Assert.Null(chat.Purposes[^1]);
    }

    [Fact]
    public void Guide_names_group_c_and_d_rules_only_when_their_switches_are_on()
    {
        var profile = new AgentProfile("Operator", AgentRoles.DesktopOperator, AgentRoster.InstructionsFor(AgentRoles.DesktopOperator));
        string[] lines = { "C2 role limits", "C3 task dependencies", "web.search", "web.fetch", "role coder", "D4 model routing" };
        string on = string.Join("\n", LlmAgentBrain.BuildMessages(Context(profile), Flags()).Select(m => m.Content));
        foreach (string line in lines) Assert.Contains(line, on);

        string off = string.Join("\n", LlmAgentBrain.BuildMessages(Context(profile), Flags("C2", "C3", "C6", "D4")).Select(m => m.Content));
        foreach (string line in lines) Assert.DoesNotContain(line, off);
        Assert.Contains("desktop.focus", off); // base tools stay
    }
}
