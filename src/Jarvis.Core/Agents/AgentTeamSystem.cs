using System.Collections.Concurrent;
using System.Text.Json;
using System.Threading.Channels;
using Jarvis.Core.Actions;
using Jarvis.Core.Bridge;
using Jarvis.Core.Features;
using Jarvis.Core.Memory;
using Jarvis.Core.Usage;

namespace Jarvis.Core.Agents;

/// <summary>
/// The internal team. Each agent is an async actor with its own inbox, private
/// memory namespace, live status and task loop. Messages never block the sender
/// or the receiver: the receiver chooses when and how to act on its inbox.
/// </summary>
public sealed class AgentTeamSystem : IAsyncDisposable
{
    private readonly CancellationTokenSource _cts = new();
    private readonly ConcurrentDictionary<string, AgentActor> _agents = new(StringComparer.OrdinalIgnoreCase);
    private readonly ConcurrentDictionary<string, Team> _teams = new();
    private readonly object _logLock = new();
    private readonly string? _logPath;
    private readonly IReadOnlyDictionary<string, AgentPermissions>? _permissionOverrides;
    private readonly Func<AgentProfile, AgentPermissions?>? _permissionLookup;
    private readonly FeatureFlags _features;
    // K12: optional sink for per-turn task metrics (time, model calls, tokens, cost).
    private readonly ITaskUsageSink? _usageSink;

    public IAgentBrain Brain { get; }
    public TaskHarness Harness { get; }
    public MemoryStore Memory { get; }
    /// <summary>J5: saved task checkpoints (optional).</summary>
    public TaskCheckpointStore? Checkpoints { get; }

    public event Action<AgentSnapshot>? AgentUpdated;
    public event Action<string>? UserFacing;

    public AgentTeamSystem(IAgentBrain brain, TaskHarness harness, MemoryStore memory, string? eventLogPath = null,
        IReadOnlyDictionary<string, AgentPermissions>? permissions = null, FeatureFlags? features = null,
        Func<AgentProfile, AgentPermissions?>? permissionLookup = null, TaskCheckpointStore? checkpoints = null, ITaskUsageSink? usageSink = null)
    {
        Brain = brain;
        Harness = harness;
        Memory = memory;
        Checkpoints = checkpoints;
        _usageSink = usageSink;
        _logPath = eventLogPath;
        // C2: optional per-name or per-role permission overrides on top of the role defaults.
        _permissionOverrides = permissions ?? new Dictionary<string, AgentPermissions>(StringComparer.OrdinalIgnoreCase);
        _permissionLookup = permissionLookup;
        _features = features ?? new FeatureFlags();
        if (!string.IsNullOrWhiteSpace(_logPath)) Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(_logPath))!);
        var chef = new AgentActor(this, new AgentProfile("Chef", AgentRoles.Chef, AgentRoster.InstructionsFor(AgentRoles.Chef)));
        _agents[chef.Name] = chef;
        chef.Start(_cts.Token);
        foreach (var (name, role) in AgentRoster.DefaultAgents)
        {
            var actor = new AgentActor(this, new AgentProfile(name, role, AgentRoster.InstructionsFor(role)));
            _agents[name] = actor;
            actor.Start(_cts.Token);
        }
    }

    // ---------- public controls ----------
    public Task<string> AskChefAsync(string text, string session = "main", CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(text)) throw new ArgumentException("A message is required.", nameof(text));
        var chef = _agents["Chef"];
        string taskId = "chat-" + Guid.NewGuid().ToString("N")[..8];
        var payload = ToElement(new Dictionary<string, object?> { ["text"] = text, ["session"] = string.IsNullOrWhiteSpace(session) ? "main" : session });
        var reply = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        chef.Send(new AgentEnvelope(new AgentMessage { From = "User", To = "Chef", Kind = "user.message", TaskId = taskId, Payload = payload, ReplyTo = "User" }, reply));
        return reply.Task.WaitAsync(ct);
    }

    /// <summary>J5: saved checkpoints, newest first. Empty when the switch is off or no store is attached.</summary>
    public IReadOnlyList<TaskCheckpoint> GetCheckpoints()
    {
        if (!FeatureOn("J5") || Checkpoints is null) return Array.Empty<TaskCheckpoint>();
        return Checkpoints.List();
    }

    /// <summary>J5: continue an unfinished task from the last verified step. Without an id the newest unfinished task is used.</summary>
    public async Task<string> ResumeCheckpointAsync(string? id = null, CancellationToken ct = default)
    {
        if (!FeatureOn("J5")) throw new InvalidOperationException("The J5 checkpoint switch is off.");
        var store = Checkpoints ?? throw new InvalidOperationException("No checkpoint store is available.");
        var cp = string.IsNullOrWhiteSpace(id) ? store.LatestUnfinished() : store.Get(id.Trim());
        if (cp is null) throw new KeyNotFoundException(string.IsNullOrWhiteSpace(id) ? "There is no unfinished task to resume." : $"No checkpoint with id '{id}' was found.");
        if (string.Equals(cp.Status, "completed", StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException($"Checkpoint {cp.Id} is already completed.");
        var lines = new List<string> { $"Resume checkpoint {cp.Id} from the last verified step.", "Goal: " + cp.Goal };
        if (cp.Steps.Count == 0) lines.Add("No step has been verified yet.");
        else
        {
            lines.Add("Steps already verified (do not repeat these):");
            for (int i = 0; i < cp.Steps.Count; i++)
                lines.Add($"{i + 1}. {cp.Steps[i].Method} {cp.Steps[i].Target} - {cp.Steps[i].Detail}".Trim());
        }
        if (!string.IsNullOrWhiteSpace(cp.Note)) lines.Add("Where it stopped: " + cp.Note);
        lines.Add("Continue with the next step and finish the task.");
        string text = string.Join("\n", lines);
        var chef = _agents["Chef"];
        string taskId = "resume-" + Guid.NewGuid().ToString("N")[..8];
        var payload = ToElement(new Dictionary<string, object?>
        {
            ["text"] = text, ["session"] = string.IsNullOrWhiteSpace(cp.Session) ? "main" : cp.Session, ["checkpoint_id"] = cp.Id,
        });
        var reply = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        chef.Send(new AgentEnvelope(new AgentMessage { From = "User", To = "Chef", Kind = "user.message", TaskId = taskId, Payload = payload, ReplyTo = "User" }, reply));
        return await reply.Task.WaitAsync(ct).ConfigureAwait(false);
    }

    public AgentSnapshot InspectAgent(string name) => GetActor(name).Snapshot();

    /// <summary>Returns the live snapshot now, and also asks the agent for a status reply without stopping its work.</summary>
    public AgentSnapshot AskStatus(string asker, string target, string question = "")
    {
        var actor = GetActor(target);
        var snapshot = actor.Snapshot();
        if (!target.Equals("Chef", StringComparison.OrdinalIgnoreCase))
        {
            var payload = ToElement(new Dictionary<string, object?> { ["question"] = question, ["asker"] = asker });
            actor.Send(new AgentEnvelope(new AgentMessage { From = asker, To = target, Kind = "status.query", TeamId = snapshot.TeamId, Payload = payload }));
        }
        return snapshot;
    }

    public IReadOnlyList<AgentSnapshot> GetAgents() => _agents.Values.Select(a => a.Snapshot()).OrderBy(a => a.Role == AgentRoles.Chef ? 0 : 1).ThenBy(a => a.Name, StringComparer.OrdinalIgnoreCase).ToList();
    public IReadOnlyCollection<Team> GetTeams() => _teams.Values.ToList();

    // ---------- C2 permissions, limits and ranks ----------
    internal bool FeatureOn(string id) => _features.IsEnabled(id);

    internal AgentPermissions PermissionsFor(AgentProfile profile)
    {
        if (!FeatureOn("C2")) return AgentPermissions.Unlimited();
        if (_permissionOverrides is not null)
        {
            if (_permissionOverrides.TryGetValue(profile.Name, out var byName)) return byName;
            if (_permissionOverrides.TryGetValue(profile.Role, out var byRole)) return byRole;
        }
        // F4: saved role permission overrides from the Control Center apply live.
        var saved = _permissionLookup?.Invoke(profile);
        if (saved is not null) return saved;
        return AgentRoster.PermissionsFor(profile.Role);
    }

    /// <summary>C3: the board in dependency order for the Teams view and tests.</summary>
    public IReadOnlyList<TeamTask> GetSchedule(string teamId)
    {
        if (!_teams.TryGetValue(teamId ?? "", out var team)) throw new KeyNotFoundException($"No team with id '{teamId}'.");
        lock (team.SyncRoot) return TeamSchedule.Order(team.Tasks);
    }

    /// <summary>C3: start tasks whose dependencies are all Done, in dependency order. Returns the started task ids.</summary>
    internal async Task<List<string>> DispatchReadyTasksAsync(Team team, CancellationToken ct)
    {
        var dispatched = new List<string>();
        if (!FeatureOn("C3")) return dispatched;
        var ready = new List<(string Id, string Assignee, string AssignedBy, string Title, string Goal)>();
        lock (team.SyncRoot)
        {
            var done = new HashSet<string>(team.Tasks.Where(t => t.Status == TeamTaskStatus.Done).Select(t => t.Id), StringComparer.OrdinalIgnoreCase);
            foreach (var task in TeamSchedule.Order(team.Tasks))
            {
                if (task.Status != TeamTaskStatus.Pending) continue;
                if (task.DependsOn.Count == 0 || !task.DependsOn.All(done.Contains)) continue;
                task.Status = TeamTaskStatus.InProgress;
                task.UpdatedAt = DateTimeOffset.UtcNow;
                ready.Add((task.Id, task.AssignedTo, task.AssignedBy, task.Title, string.IsNullOrWhiteSpace(task.Goal) ? task.Title : task.Goal));
            }
        }
        foreach (var item in ready)
        {
            string from = string.IsNullOrWhiteSpace(item.AssignedBy) ? team.Leader : item.AssignedBy;
            var payload = ToElement(new Dictionary<string, object?> { ["title"] = item.Title, ["goal"] = item.Goal, ["team_id"] = team.Id, ["assigned_by"] = from });
            Post(new AgentMessage { From = from, To = item.Assignee, Kind = "task.assign", TeamId = team.Id, TaskId = item.Id, Payload = payload });
            Log(new { type = "task.unblocked", teamId = team.Id, taskId = item.Id, to = item.Assignee });
            dispatched.Add(item.Id);
        }
        await Task.CompletedTask.ConfigureAwait(false);
        return dispatched;
    }

    // ---------- team building and message routing ----------
    private AgentActor GetActor(string name)
    {
        if (!_agents.TryGetValue((name ?? "").Trim(), out var actor)) throw new KeyNotFoundException($"No agent named '{name}'.");
        return actor;
    }

    internal IReadOnlyList<string> Teammates(AgentActor actor)
    {
        var profile = actor.Profile;
        if (profile.TeamId != null && _teams.TryGetValue(profile.TeamId, out var team))
        {
            lock (team.SyncRoot)
                return team.Members.Where(m => !m.Equals(actor.Name, StringComparison.OrdinalIgnoreCase)).Take(12).ToList();
        }
        return _agents.Values.Where(a => !a.Name.Equals(actor.Name, StringComparison.OrdinalIgnoreCase) && !a.Name.Equals("Chef", StringComparison.OrdinalIgnoreCase))
            .Select(a => a.Name).Take(12).ToList();
    }

    private static string NormalizeTarget(string to) => string.Equals(to?.Trim(), "user", StringComparison.OrdinalIgnoreCase) ? "Chef" : (to ?? "").Trim();

    private bool Post(AgentMessage message)
    {
        message.To = NormalizeTarget(message.To);
        if (!_agents.TryGetValue(message.To, out var target)) return false;
        target.Send(new AgentEnvelope(message));
        return true;
    }

    private static JsonElement ToElement(object? payload)
    {
        if (payload is null) return default;
        if (payload is JsonElement element) return element.Clone();
        return JsonSerializer.SerializeToElement(payload, BridgeClient.Json);
    }

    private Team? TeamOf(AgentActor actor) => actor.Profile.TeamId is { } id && _teams.TryGetValue(id, out var team) ? team : null;

    private static string? Str(JsonElement payload, string name) =>
        payload.ValueKind == JsonValueKind.Object && payload.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.String ? value.GetString() : null;

    /// <summary>K12: writes one finished turn to the usage sink; a failed write is ignored so the turn result stands.</summary>
    internal async Task RecordUsageAsync(TaskUsageRecord record)
    {
        if (_usageSink is null) return;
        try { await _usageSink.RecordAsync(record, CancellationToken.None).ConfigureAwait(false); }
        catch { /* usage numbers are advisory; never break a turn for them */ }
    }

    private static string PayloadText(JsonElement payload)
    {
        if (payload.ValueKind is JsonValueKind.Undefined or JsonValueKind.Null) return "";
        string raw = payload.ValueKind == JsonValueKind.String ? payload.GetString() ?? "" : payload.GetRawText();
        return raw.Length > 4000 ? raw[..4000] : raw;
    }

    internal async Task<Team> CreateTeamAsync(TeamPlan plan, AgentActor chef, CancellationToken ct)
    {
        if (!chef.Name.Equals("Chef", StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException("Only the Chef can form a team.");
        string goal = (plan.Goal ?? "").Trim();
        if (goal.Length == 0) throw new InvalidOperationException("A team needs a goal.");
        if (goal.Length > 1200) goal = goal[..1200];
        var members = (plan.Members ?? new()).Where(m => !string.IsNullOrWhiteSpace(m.Name)).ToList();
        string leader = (plan.Leader ?? "").Trim();
        if (leader.Length == 0) throw new InvalidOperationException("A team needs a named leader.");
        if (leader.Equals("Chef", StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException("Chef controls the team from outside; pick another agent as leader.");
        if (!members.Any(m => m.Name.Trim().Equals(leader, StringComparison.OrdinalIgnoreCase)))
            members.Insert(0, new TeamMemberPlan { Name = leader, Role = AgentRoles.TeamLeader, Task = "Lead the team and track every task to a verified result." });
        if (members.Count > 6) throw new InvalidOperationException("A team can have at most six working agents. Split the goal into phases.");
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var m in members)
        {
            m.Name = m.Name.Trim();
            if (m.Name.Length is 0 or > 40) throw new InvalidOperationException("Every team member needs a name of up to 40 characters.");
            if (m.Name.Equals("Chef", StringComparison.OrdinalIgnoreCase) || !seen.Add(m.Name)) throw new InvalidOperationException($"Invalid or duplicate team member: {m.Name}");
            if (m.Name.Equals("User", StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException("'User' is not an agent name.");
            if (_agents.TryGetValue(m.Name, out var existing))
            {
                if (existing.IsBusy) throw new InvalidOperationException($"{m.Name} is busy. Pick another teammate or wait.");
                if (existing.Profile.TeamId != null) throw new InvalidOperationException($"{m.Name} is already in another team.");
            }
        }

        string teamId = "team-" + Guid.NewGuid().ToString("N")[..8];
        var team = new Team { Id = teamId, Goal = goal, Leader = leader, Members = members.Select(m => m.Name).ToList() };
        lock (team.SyncRoot)
        {
            team.Tasks.Add(new TeamTask { Id = "lead-" + teamId, Title = "Lead: " + (goal.Length > 120 ? goal[..120] : goal), AssignedTo = leader, AssignedBy = "Chef", Status = TeamTaskStatus.InProgress });
        }
        _teams[teamId] = team;

        foreach (var m in members)
        {
            string role = leader.Equals(m.Name, StringComparison.OrdinalIgnoreCase) ? AgentRoles.TeamLeader : AgentRoster.RoleForNewAgent(m.Name, m.Role);
            string instructions = AgentRoster.InstructionsFor(role) + (string.IsNullOrWhiteSpace(m.Instructions) ? "" : "\n" + m.Instructions!.Trim());
            AgentActor actor;
            if (_agents.TryGetValue(m.Name, out var existing))
            {
                existing.JoinTeam(teamId, leader, goal, instructions, role);
                actor = existing;
            }
            else
            {
                actor = new AgentActor(this, new AgentProfile(m.Name, role, instructions, teamId, leader, goal));
                _agents[m.Name] = actor;
                actor.Start(_cts.Token);
            }
        }

        var summaries = members.Select(m => new Dictionary<string, object?>
        {
            ["name"] = m.Name, ["role"] = leader.Equals(m.Name, StringComparison.OrdinalIgnoreCase) ? AgentRoles.TeamLeader : AgentRoster.RoleForNewAgent(m.Name, m.Role),
            ["suggested_task"] = m.Task ?? "",
        }).ToList();
        var leadPayload = ToElement(new Dictionary<string, object?>
        {
            ["goal"] = goal, ["team_id"] = teamId, ["role"] = "team_leader", ["members"] = summaries,
            ["instruction"] = "Assign work to your teammates now. Track their results, then send one final verified summary to Chef.",
        });
        Post(new AgentMessage { From = "Chef", To = leader, Kind = "task.assign", TeamId = teamId, TaskId = "lead-" + teamId, Payload = leadPayload });
        Log(new { type = "team.created", teamId, goal, leader, members = team.Members });
        await Task.CompletedTask.ConfigureAwait(false);
        return team;
    }

    internal async Task AssignDelegationAsync(AgentActor from, Delegation delegation, CancellationToken ct)
    {
        string targetName = NormalizeTarget(delegation.To);
        string goal = (delegation.Goal ?? "").Trim();
        if (targetName.Length == 0 || targetName.Equals("Chef", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("A delegation needs a working teammate, not Chef.");
        if (targetName.Equals(from.Name, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("An agent cannot delegate to itself.");
        if (goal.Length == 0) throw new InvalidOperationException("A delegated task needs a goal.");
        var team = TeamOf(from);
        // C2 ranks: an agent assigns work only to a teammate of equal or lower rank.
        string targetRoleForRank = _agents.TryGetValue(targetName, out var probe) ? probe.Profile.Role : AgentRoster.RoleForNewAgent(targetName, null);
        if (FeatureOn("C2") && !from.Profile.Role.Equals(AgentRoles.Chef, StringComparison.OrdinalIgnoreCase)
            && AgentRoster.RankLevel(from.Profile.Role) > AgentRoster.RankLevel(targetRoleForRank))
            throw new InvalidOperationException($"{targetName} ({AgentRoster.RankName(targetRoleForRank)}) has a higher rank than {from.Name} ({AgentRoster.RankName(from.Profile.Role)}). Only an equal or higher rank can assign work.");
        AgentActor target;
        if (_agents.TryGetValue(targetName, out var existing))
        {
            if (existing.Profile.TeamId != null && from.Profile.TeamId != null && !existing.Profile.TeamId.Equals(from.Profile.TeamId, StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException($"{targetName} is in another team.");
            if (existing.IsBusy) throw new InvalidOperationException($"{targetName} is busy with another task.");
            if (team != null && existing.Profile.TeamId == null)
            {
                existing.JoinTeam(team.Id, team.Leader, team.Goal, "", AgentRoster.RoleForNewAgent(targetName, null));
                lock (team.SyncRoot) if (!team.Members.Contains(targetName, StringComparer.OrdinalIgnoreCase)) team.Members.Add(targetName);
            }
            target = existing;
        }
        else
        {
            string role = AgentRoster.RoleForNewAgent(targetName, null);
            var profile = team != null
                ? new AgentProfile(targetName, role, AgentRoster.InstructionsFor(role), team.Id, team.Leader, goal)
                : new AgentProfile(targetName, role, AgentRoster.InstructionsFor(role), null, "Chef", goal);
            target = new AgentActor(this, profile);
            _agents[targetName] = target;
            target.Start(_cts.Token);
            if (team != null) lock (team.SyncRoot) if (!team.Members.Contains(targetName, StringComparer.OrdinalIgnoreCase)) team.Members.Add(targetName);
        }
        string taskId = string.IsNullOrWhiteSpace(delegation.TaskId) ? "task-" + Guid.NewGuid().ToString("N")[..8] : delegation.TaskId!;
        string title = string.IsNullOrWhiteSpace(delegation.Title) ? (goal.Length > 120 ? goal[..120] : goal) : delegation.Title!.Trim();
        if (team != null)
        {
            bool waiting = false;
            lock (team.SyncRoot)
            {
                var task = team.Tasks.FirstOrDefault(t => t.Id == taskId);
                if (task is null)
                {
                    task = new TeamTask { Id = taskId, AssignedTo = target.Name, AssignedBy = from.Name, Status = TeamTaskStatus.InProgress };
                    team.Tasks.Add(task);
                }
                task.Title = title.Length > 200 ? title[..200] : title;
                task.Goal = goal.Length > 1200 ? goal[..1200] : goal;
                // C3: keep only dependencies that exist on the board; reject cycles.
                if (FeatureOn("C3") && delegation.DependsOn is { Count: > 0 })
                {
                    var others = team.Tasks.Where(t => !t.Id.Equals(taskId, StringComparison.OrdinalIgnoreCase)).ToList();
                    var known = others.GroupBy(t => t.Id, StringComparer.OrdinalIgnoreCase).ToDictionary(g => g.Key, g => g.First(), StringComparer.OrdinalIgnoreCase);
                    var deps = new List<string>();
                    foreach (string raw in delegation.DependsOn)
                    {
                        string needle = (raw ?? "").Trim();
                        if (needle.Length == 0) continue;
                        string? matchId = known.TryGetValue(needle, out var byId)
                            ? byId.Id
                            : others.FirstOrDefault(t => t.Title.Equals(needle, StringComparison.OrdinalIgnoreCase))?.Id;
                        if (matchId is null) throw new InvalidOperationException($"Unknown dependency '{needle}'. Use the taskId or the exact title of an earlier task.");
                        if (!deps.Contains(matchId, StringComparer.OrdinalIgnoreCase)) deps.Add(matchId);
                    }
                    if (TeamSchedule.WouldCycle(others, taskId, deps))
                        throw new InvalidOperationException("Task dependencies form a cycle; a task cannot wait for itself.");
                    task.DependsOn = deps;
                }
                waiting = task.DependsOn.Count > 0 && !task.DependsOn.All(dep => team.Tasks.Any(t => t.Id.Equals(dep, StringComparison.OrdinalIgnoreCase) && t.Status == TeamTaskStatus.Done));
                task.Status = waiting ? TeamTaskStatus.Pending : TeamTaskStatus.InProgress;
                task.UpdatedAt = DateTimeOffset.UtcNow;
            }
            if (waiting)
            {
                Log(new { type = "task.waiting", teamId = team.Id, taskId, from = from.Name, to = target.Name, title });
                await Task.CompletedTask.ConfigureAwait(false);
                return;
            }
        }
        var payload = ToElement(new Dictionary<string, object?> { ["title"] = title, ["goal"] = goal, ["team_id"] = team?.Id, ["assigned_by"] = from.Name });
        if (!Post(new AgentMessage { From = from.Name, To = target.Name, Kind = "task.assign", TeamId = team?.Id ?? target.Profile.TeamId, TaskId = taskId, Payload = payload }))
            throw new InvalidOperationException($"Could not reach {target.Name}.");
        Log(new { type = "task.assigned", teamId = team?.Id, taskId, from = from.Name, to = target.Name, title });
        await Task.CompletedTask.ConfigureAwait(false);
    }

    internal async Task SendOutgoingAsync(AgentActor from, OutgoingMessage outgoing, CancellationToken ct)
    {
        string targetName = NormalizeTarget(outgoing.To);
        if (targetName.Length == 0) throw new InvalidOperationException("A message needs a recipient.");
        if (!_agents.ContainsKey(targetName)) throw new InvalidOperationException($"No agent named '{targetName}'. Teammates: {string.Join(", ", Teammates(from))}.");
        string kind = string.IsNullOrWhiteSpace(outgoing.Kind) ? "task.update" : outgoing.Kind.Trim().ToLowerInvariant();
        var payload = ToElement(outgoing.Payload);
        var team = TeamOf(from);
        string? taskId = outgoing.TaskId;
        var targetActor = GetActor(targetName);
        if (team is null && from.Profile.TeamId is null) team = TeamOf(targetActor);

        if (kind == "task.assign")
        {
            if (taskId is null) taskId = "task-" + Guid.NewGuid().ToString("N")[..8];
            string title = Str(payload, "title") ?? Str(payload, "goal") ?? "Assigned task";
            if (team != null)
            {
                lock (team.SyncRoot)
                {
                    var task = team.Tasks.FirstOrDefault(t => t.Id == taskId);
                    if (task is null) { task = new TeamTask { Id = taskId, AssignedTo = targetName, AssignedBy = from.Name }; team.Tasks.Add(task); }
                    task.Title = title.Length > 200 ? title[..200] : title;
                    task.Status = TeamTaskStatus.InProgress;
                    task.UpdatedAt = DateTimeOffset.UtcNow;
                }
            }
        }
        else if (team != null && kind == "task.update")
        {
            if (UpdateTaskFromPayload(team, from, targetName, taskId, payload))
                await DispatchReadyTasksAsync(team, ct).ConfigureAwait(false);
        }
        else if (team != null && kind == "help.request")
        {
            lock (team.SyncRoot)
            {
                var task = FindTask(team, taskId, from.Name) ?? FindTask(team, null, from.Name);
                if (task != null) { task.Status = TeamTaskStatus.Blocked; task.UpdatedAt = DateTimeOffset.UtcNow; }
            }
        }

        if (!Post(new AgentMessage { From = from.Name, To = targetName, Kind = kind, TeamId = team?.Id ?? from.Profile.TeamId, TaskId = taskId, Payload = payload, ReplyTo = from.Name }))
            throw new InvalidOperationException($"Could not reach {targetName}.");
        Log(new { type = "message", kind, from = from.Name, to = targetName, teamId = team?.Id, taskId });
        await Task.CompletedTask.ConfigureAwait(false);
    }

    private static TeamTask? FindTask(Team team, string? taskId, string? assignedTo)
    {
        if (!string.IsNullOrWhiteSpace(taskId)) return team.Tasks.FirstOrDefault(t => t.Id == taskId);
        if (string.IsNullOrWhiteSpace(assignedTo)) return null;
        return team.Tasks.LastOrDefault(t => t.AssignedTo.Equals(assignedTo, StringComparison.OrdinalIgnoreCase) && t.Status is TeamTaskStatus.InProgress or TeamTaskStatus.Blocked);
    }

    private static bool UpdateTaskFromPayload(Team team, AgentActor from, string target, string? taskId, JsonElement payload)
    {
        string? status = Str(payload, "status")?.ToLowerInvariant();
        string? title = Str(payload, "title");
        string? result = Str(payload, "result") ?? Str(payload, "summary");
        lock (team.SyncRoot)
        {
            var task = FindTask(team, taskId, target.StartsWith("Chef", StringComparison.OrdinalIgnoreCase) ? from.Name : target) ?? FindTask(team, taskId, from.Name);
            if (task is null && !string.IsNullOrWhiteSpace(taskId))
            {
                task = new TeamTask { Id = taskId!, AssignedTo = target, AssignedBy = from.Name, Status = TeamTaskStatus.InProgress };
                team.Tasks.Add(task);
            }
            if (task is null) return false;
            if (!string.IsNullOrWhiteSpace(title)) task.Title = title!.Length > 200 ? title[..200] : title;
            if (!string.IsNullOrWhiteSpace(result)) task.Result = result!.Length > 2000 ? result[..2000] : result;
            task.Status = status switch { "done" or "completed" => TeamTaskStatus.Done, "blocked" or "failed" => TeamTaskStatus.Blocked, "pending" => TeamTaskStatus.Pending, _ => TeamTaskStatus.InProgress };
            task.UpdatedAt = DateTimeOffset.UtcNow;
            return task.Status == TeamTaskStatus.Done;
        }
    }

    internal async Task<string> SendHelpRequestAsync(AgentActor from, string helper, string problem, CancellationToken ct, IReadOnlyList<string>? tried = null)
    {
        var targets = new[] { helper, from.Profile.Leader, "Chef" }.Where(n => !string.IsNullOrWhiteSpace(n)).Select(n => n!).Distinct(StringComparer.OrdinalIgnoreCase).ToList();
        string chosen = "Chef";
        var team = TeamOf(from);
        foreach (var candidate in targets)
        {
            if (candidate.Equals(from.Name, StringComparison.OrdinalIgnoreCase)) continue;
            if (_agents.ContainsKey(candidate)) { chosen = candidate; break; }
        }
        if (team != null)
        {
            lock (team.SyncRoot)
            {
                var task = FindTask(team, from.TaskId, from.Name) ?? FindTask(team, null, from.Name);
                if (task != null) { task.Status = TeamTaskStatus.Blocked; task.UpdatedAt = DateTimeOffset.UtcNow; }
            }
        }
        // H2: show the helper which method+target+args fingerprints already failed, so nobody retries them.
        var payload = ToElement(new Dictionary<string, object?> { ["request"] = "help", ["from"] = from.Name, ["problem"] = problem, ["team_id"] = team?.Id, ["task_id"] = from.TaskId, ["tried"] = tried ?? new List<string>() });
        Post(new AgentMessage { From = from.Name, To = chosen, Kind = "help.request", TeamId = team?.Id, TaskId = from.TaskId, Payload = payload, ReplyTo = from.Name });
        Log(new { type = "help.request", from = from.Name, to = chosen, problem });
        await Task.CompletedTask.ConfigureAwait(false);
        return chosen;
    }

    internal async Task SendResultAsync(AgentActor from, string to, string final, string? taskId, string verified, CancellationToken ct)
    {
        string targetName = NormalizeTarget(to);
        if (!_agents.ContainsKey(targetName)) targetName = "Chef";
        var team = TeamOf(from);
        var payload = ToElement(new Dictionary<string, object?> { ["summary"] = final, ["from"] = from.Name, ["task_id"] = taskId, ["last_verified"] = verified });
        if (!Post(new AgentMessage { From = from.Name, To = targetName, Kind = "result", TeamId = team?.Id, TaskId = taskId, Payload = payload, ReplyTo = from.Name }))
            throw new InvalidOperationException($"Could not deliver the result to {targetName}.");
        bool finished = false;
        if (team != null)
        {
            lock (team.SyncRoot)
            {
                var task = FindTask(team, taskId, from.Name) ?? FindTask(team, null, from.Name);
                if (task != null)
                {
                    task.Status = TeamTaskStatus.Done;
                    task.Result = final.Length > 2000 ? final[..2000] : final;
                    task.UpdatedAt = DateTimeOffset.UtcNow;
                    finished = true;
                }
                if (from.Name.Equals(team.Leader, StringComparison.OrdinalIgnoreCase) && targetName.Equals("Chef", StringComparison.OrdinalIgnoreCase)) team.Status = "done";
            }
        }
        // C3: tasks that waited on this one can start now.
        if (finished) await DispatchReadyTasksAsync(team!, ct).ConfigureAwait(false);
        await Task.CompletedTask.ConfigureAwait(false);
    }

    /// <summary>
    /// I2: a local system event (for example a hardware alert) is put into Chef's inbox and
    /// the shared log. No model call starts here; Chef sees it on its next turn and answers.
    /// </summary>
    public bool NotifyChef(string kind, string text)
    {
        if (string.IsNullOrWhiteSpace(text)) return false;
        string cleanKind = string.IsNullOrWhiteSpace(kind) ? "system.event" : kind.Trim().ToLowerInvariant();
        var payload = ToElement(new Dictionary<string, object?> { ["text"] = text.Trim(), ["kind"] = cleanKind });
        bool delivered = Post(new AgentMessage { From = "System", To = "Chef", Kind = cleanKind, Payload = payload, ReplyTo = "" });
        Log(new { type = "system.event", kind = cleanKind, text = text.Trim() });
        return delivered;
    }

    internal void EmitUser(string text)
    {
        if (string.IsNullOrWhiteSpace(text)) return;
        Log(new { type = "user.facing", text });
        try { UserFacing?.Invoke(text); } catch { }
    }

    internal void RaiseAgent(AgentSnapshot snapshot)
    {
        try { AgentUpdated?.Invoke(snapshot); } catch { }
    }

    private void Log(object entry)
    {
        if (string.IsNullOrWhiteSpace(_logPath)) return;
        try
        {
            string line = JsonSerializer.Serialize(new { at = DateTimeOffset.UtcNow, entry }, BridgeClient.Json) + "\n";
            lock (_logLock) File.AppendAllText(_logPath!, line);
        }
        catch { }
    }

    public async ValueTask DisposeAsync()
    {
        foreach (var actor in _agents.Values) actor.Complete();
        _cts.Cancel();
        foreach (var actor in _agents.Values)
        {
            try { await actor.WaitAsync().ConfigureAwait(false); } catch { }
        }
        _cts.Dispose();
    }

    // =====================================================================
    internal sealed record AgentEnvelope(AgentMessage Message, TaskCompletionSource<string>? Reply = null);

    internal sealed class AgentActor
    {
        private readonly AgentTeamSystem _system;
        private readonly Channel<AgentEnvelope> _inbox = Channel.CreateUnbounded<AgentEnvelope>(new UnboundedChannelOptions { SingleReader = true, SingleWriter = false });
        private readonly object _sync = new();
        private Task _task = Task.CompletedTask;
        private bool _busy;
        private string _state = "Idle";
        private string _currentWork = "";
        private string _lastVerified = "";
        private string _waitingOn = "";
        private int _failedAttempts;
        private string? _replyTo;
        private string? _taskId;
        private DateTimeOffset _updated = DateTimeOffset.UtcNow;

        public AgentProfile Profile { get; private set; }

        public AgentActor(AgentTeamSystem system, AgentProfile profile)
        {
            _system = system;
            Profile = profile;
        }

        public string Name => Profile.Name;
        public string? TaskId { get { lock (_sync) return _taskId; } }
        public bool IsBusy { get { lock (_sync) return _busy; } }

        public void Start(CancellationToken ct) { _task = Task.Run(() => RunAsync(ct), CancellationToken.None); }
        public void Complete() => _inbox.Writer.TryComplete();
        public Task WaitAsync() => _task;
        public void Send(AgentEnvelope envelope) => _inbox.Writer.TryWrite(envelope);

        public void JoinTeam(string teamId, string leader, string? goal, string instructions, string role)
        {
            lock (_sync)
            {
                if (_busy) throw new InvalidOperationException($"{Name} is busy.");
                if (Profile.TeamId != null && !Profile.TeamId.Equals(teamId, StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException($"{Name} is already in another team.");
                string merged = string.IsNullOrWhiteSpace(instructions) || Profile.Instructions.Contains(instructions, StringComparison.Ordinal) ? Profile.Instructions : Profile.Instructions + "\n" + instructions;
                Profile = Profile with { TeamId = teamId, Leader = leader, Goal = goal, Instructions = merged, Role = Profile.Role == AgentRoles.Worker ? role : Profile.Role };
                if (Profile.Role == AgentRoles.Chef) Profile = Profile with { Role = AgentRoles.Chef };
            }
        }

        public AgentSnapshot Snapshot()
        {
            lock (_sync)
                return new AgentSnapshot(Name, Profile.Role, Profile.TeamId, Profile.Leader != null && Profile.Leader.Equals(Name, StringComparison.OrdinalIgnoreCase), _state, _busy, _currentWork, _lastVerified, _waitingOn, _failedAttempts, Profile.Leader, _updated, AgentRoster.RankName(Profile.Role));
        }

        private void SetState(string state, string work, bool busy, string? waitingOn = null)
        {
            AgentSnapshot snapshot;
            lock (_sync)
            {
                _state = state;
                _currentWork = work;
                _busy = busy;
                if (waitingOn != null) _waitingOn = waitingOn;
                _updated = DateTimeOffset.UtcNow;
                snapshot = SnapshotUnsafe();
            }
            _system.RaiseAgent(snapshot);
        }

        private void SetLastVerified(string value)
        {
            AgentSnapshot snapshot;
            lock (_sync) { _lastVerified = value.Length > 500 ? value[..500] : value; _updated = DateTimeOffset.UtcNow; snapshot = SnapshotUnsafe(); }
            _system.RaiseAgent(snapshot);
        }

        private AgentSnapshot SnapshotUnsafe() => new(Name, Profile.Role, Profile.TeamId, Profile.Leader != null && Profile.Leader.Equals(Name, StringComparison.OrdinalIgnoreCase), _state, _busy, _currentWork, _lastVerified, _waitingOn, _failedAttempts, Profile.Leader, _updated, AgentRoster.RankName(Profile.Role));

        private async Task RunAsync(CancellationToken ct)
        {
            try
            {
                while (await _inbox.Reader.WaitToReadAsync(ct).ConfigureAwait(false))
                {
                    var batch = new List<AgentEnvelope>();
                    while (batch.Count < 8 && _inbox.Reader.TryRead(out var env)) batch.Add(env);
                    if (batch.Count == 0) continue;
                    try { await ProcessAsync(batch, ct).ConfigureAwait(false); }
                    catch (OperationCanceledException) { throw; }
                    catch (Exception e)
                    {
                        AgentSnapshot snapshot;
                        lock (_sync) { _state = "Error"; _busy = false; _currentWork = ""; _lastVerified = "Error: " + e.Message; _updated = DateTimeOffset.UtcNow; snapshot = SnapshotUnsafe(); }
                        _system.RaiseAgent(snapshot);
                        foreach (var env in batch) env.Reply?.TrySetResult("I could not finish that: " + e.Message);
                    }
                }
            }
            catch (OperationCanceledException) { }
            catch (ChannelClosedException) { }
        }

        private async Task ProcessAsync(List<AgentEnvelope> batch, CancellationToken ct)
        {
            bool isChef = Profile.Role == AgentRoles.Chef;
            string session = isChef ? "main" : "agent:" + Name;
            AgentEnvelope? userEnv = null;
            string? userText = null;
            string? replyText = null;
            TaskCheckpoint? checkpoint = null;
            TaskCheckpointStore? checkpointStore = isChef && _system.FeatureOn("J5") ? _system.Checkpoints : null;
            // K12: every model call in this turn adds its usage to this scope.
            var usageScope = new TaskUsageScope("", Name);
            var outerUsageScope = TaskUsageScope.Begin(usageScope);
            var usageWatch = System.Diagnostics.Stopwatch.StartNew();
            var usageStartedAt = DateTimeOffset.UtcNow;
            string turnStatus = "completed";
            try
            {
            foreach (var env in batch)
            {
                var msg = env.Message;
                if (msg.Kind == "user.message")
                {
                    userEnv = env;
                    userText = Str(msg.Payload, "text") ?? "";
                    session = Str(msg.Payload, "session") ?? "main";
                    if (!isChef) session = "agent:" + Name;
                    if (isChef) await _system.Memory.AddShortTermAsync(session, "private", Name, "user", userText, ct).ConfigureAwait(false);
                }
                else if (msg.Kind == "task.assign")
                {
                    lock (_sync) { _replyTo = msg.From; _taskId = msg.TaskId ?? _taskId; _waitingOn = ""; }
                }
                else if (msg.Kind is "help.reply" or "resource.offer") lock (_sync) _waitingOn = "";
            }

            // J5: a resume turn carries a checkpoint id and continues from its verified steps.
            if (checkpointStore != null && userEnv != null)
            {
                string? resumeId = Str(userEnv.Message.Payload, "checkpoint_id");
                if (!string.IsNullOrWhiteSpace(resumeId)) checkpoint = checkpointStore.Get(resumeId);
            }

            string firstWork = batch.Count == 1 ? $"Reading {batch[0].Message.Kind} from {batch[0].Message.From}" : $"Reviewing {batch.Count} messages";
            SetState("Thinking", firstWork, true);
            if (batch.Any(e => e.Message.Kind == "task.assign"))
            {
                // System boards show work as in progress once the worker starts its turn.
                var team = _system.TeamOf(this);
                if (team != null)
                {
                    string? myTask = TaskId;
                    lock (team.SyncRoot)
                    {
                        var task = myTask != null ? team.Tasks.FirstOrDefault(t => t.Id == myTask) : null;
                        if (task != null && task.Status == TeamTaskStatus.Pending) { task.Status = TeamTaskStatus.InProgress; task.UpdatedAt = DateTimeOffset.UtcNow; }
                    }
                }
            }

            var memoryNamespaces = new List<string> { "shared", "agent:" + Name };
            if (Profile.TeamId != null) memoryNamespaces.Add("team:" + Profile.TeamId);
            string query = string.Join("\n", batch.Select(e => $"{e.Message.Kind} from {e.Message.From}: {PayloadText(e.Message.Payload)}"));
            query += "\n" + (Profile.Goal ?? "") + "\n" + (userText ?? "");
            if (query.Length > 6000) query = query[..6000];
            IReadOnlyList<MemoryEntry> memories;
            try { memories = await _system.Memory.RecallAsync(query, memoryNamespaces, 6, ct).ConfigureAwait(false); }
            catch (Exception e) when (e is not OperationCanceledException) { memories = Array.Empty<MemoryEntry>(); }
            IReadOnlyList<ShortTermEntry> recent = await _system.Memory.RecentShortTermAsync(isChef ? session : "agent:" + Name, isChef ? 16 : 8, ct).ConfigureAwait(false);
            // E1: past episodes are recalled separately from long-term facts.
            IReadOnlyList<EpisodicEntry> episodes;
            try { episodes = await _system.Memory.RecallEpisodesAsync(query, memoryNamespaces, 4, ct).ConfigureAwait(false); }
            catch (Exception e) when (e is not OperationCanceledException) { episodes = Array.Empty<EpisodicEntry>(); }
            var context = new AgentTurnContext(Profile, Profile.TeamId, Profile.Leader, Profile.Goal, Profile.Leader != null && Profile.Leader.Equals(Name, StringComparison.OrdinalIgnoreCase),
                batch.Select(e => e.Message).ToList(), memories, recent, _system.Teammates(this), episodes);

            var decision = await _system.Brain.DecideAsync(context, ct).ConfigureAwait(false) ?? new AgentDecision();
            var actions = decision.Actions ?? new();
            var outgoing = decision.Messages ?? new();
            var delegations = decision.Delegations ?? new();

            bool blocked = false;
            string blockDetail = "";
            ActionOutcome? lastOutcome = null;
            var evidenceNotes = new List<string>();
            // C2: role permissions and per-turn limits (actions, seconds, estimated tokens).
            bool c2 = _system.FeatureOn("C2");
            var permissions = _system.PermissionsFor(Profile);
            var turnClock = System.Diagnostics.Stopwatch.StartNew();
            int actionsRun = 0;
            long estimatedTokens = (query.Length + decision.Say.Length + decision.Final.Length) / 4;
            foreach (var memory in memories) estimatedTokens += (memory.Content?.Length ?? 0) / 4;
            bool stopped = false;
            string stopDetail = "";
            // J5: a new Chef task with actions gets a checkpoint before the first step runs.
            if (checkpointStore != null && checkpoint == null && userEnv != null && actions.Count > 0)
            {
                string goal = CleanText(userText, 500);
                if (goal.Length == 0) goal = CleanText(query, 500);
                checkpoint = checkpointStore.Save(new TaskCheckpoint
                {
                    Id = "cp-" + Guid.NewGuid().ToString("N")[..8], Goal = goal, Session = session,
                    Status = "in_progress", CreatedAt = DateTimeOffset.UtcNow,
                });
            }
            foreach (var action in actions)
            {
                ct.ThrowIfCancellationRequested();
                if (c2)
                {
                    if (actionsRun >= permissions.MaxActionsPerTurn)
                    {
                        stopped = true; stopDetail = $"Turn action limit reached ({permissions.MaxActionsPerTurn} actions)."; break;
                    }
                    if (permissions.MaxSecondsPerTurn > 0 && turnClock.Elapsed.TotalSeconds > permissions.MaxSecondsPerTurn)
                    {
                        stopped = true; stopDetail = $"Turn time limit reached ({permissions.MaxSecondsPerTurn} s)."; break;
                    }
                    if (permissions.MaxTokensPerTurn > 0 && estimatedTokens > permissions.MaxTokensPerTurn)
                    {
                        stopped = true; stopDetail = $"Turn token limit reached ({permissions.MaxTokensPerTurn} tokens)."; break;
                    }
                    if (!permissions.Allows(action.Method))
                    {
                        stopped = true; stopDetail = $"{action.Method} is not permitted for role {Profile.Role}."; break;
                    }
                }
                SetState("Working", $"{action.Method} {action.Target}".Trim(), true);
                var outcome = await _system.Harness.ExecuteAsync(action, Name, ct).ConfigureAwait(false);
                lastOutcome = outcome;
                actionsRun++;
                estimatedTokens += EstimateTokens(action, outcome);
                if (outcome.Verified)
                {
                    SetLastVerified(outcome.Summary);
                    if (checkpointStore != null && checkpoint != null)
                    {
                        checkpoint.Steps.Add(new CheckpointStep
                        {
                            Method = action.Method, Target = action.Target ?? "", Risk = action.Risk ?? "",
                            Detail = CleanText(outcome.Summary, 400), VerifiedAt = DateTimeOffset.UtcNow,
                        });
                        checkpoint.Status = "in_progress";
                        checkpoint.LastVerified = CleanText(outcome.Summary, 400);
                        checkpoint = checkpointStore.Save(checkpoint);
                    }
                    string? tabId = null;
                    if (outcome.Evidence.ValueKind == JsonValueKind.Object && outcome.Evidence.TryGetProperty("tab_id", out var tabEl) && tabEl.ValueKind == JsonValueKind.String)
                        tabId = tabEl.GetString();
                    else if (action.Args != null && action.Args.TryGetValue("tab_id", out var argTab) && argTab is not null)
                        tabId = argTab.ToString();
                    if (!string.IsNullOrWhiteSpace(tabId)) evidenceNotes.Add($"{action.Method} tab_id={tabId}");
                }
                else
                {
                    blocked = true;
                    blockDetail = outcome.Detail;
                    int failedCount = Math.Max(1, outcome.Attempts.Count(a => !a.Verified));
                    lock (_sync) _failedAttempts += failedCount;
                    break;
                }
            }

            if (stopped)
            {
                // A role limit or a tool outside the role stops the turn; it is reported, not retried.
                turnStatus = "blocked";
                SetLastVerified(stopDetail);
                if (checkpointStore != null && checkpoint != null)
                {
                    checkpoint.Status = "paused";
                    checkpoint.Note = CleanText(stopDetail, 300);
                    checkpointStore.Save(checkpoint);
                }
                SetState("Idle", "", false, "");
                if (isChef)
                {
                    string message = "I could not finish that safely. " + stopDetail;
                    if (userEnv?.Reply == null) _system.EmitUser(message); else replyText = message;
                    await _system.Memory.AddShortTermAsync(session, "private", Name, "assistant", message, ct).ConfigureAwait(false);
                    if (replyText != null) userEnv!.Reply?.TrySetResult(replyText);
                }
                else
                {
                    string to = _replyTo ?? Profile.Leader ?? "Chef";
                    await _system.SendOutgoingAsync(this, new OutgoingMessage
                    {
                        To = to, Kind = "task.update", TaskId = TaskId,
                        Payload = new Dictionary<string, object?> { ["status"] = "blocked", ["result"] = "Blocked: " + stopDetail },
                    }, ct).ConfigureAwait(false);
                }
                return;
            }

            if (blocked)
            {
                turnStatus = isChef ? "failed" : "blocked";
                if (checkpointStore != null && checkpoint != null)
                {
                    checkpoint.Status = "blocked";
                    checkpoint.Note = CleanText(blockDetail, 300);
                    checkpointStore.Save(checkpoint);
                }
                if (isChef)
                {
                    string lead = lastOutcome?.VerifyState == VerificationState.Unknown ? "I could not confirm that result. " : "I could not finish that safely. ";
                    string message = lead + blockDetail;
                    if (userEnv?.Reply == null) _system.EmitUser(message);
                    await _system.Memory.AddShortTermAsync(session, "private", Name, "assistant", message, ct).ConfigureAwait(false);
                    SetState("Idle", "", false);
                    userEnv?.Reply?.TrySetResult(message);
                    return;
                }
                // After failures the agent does not try again alone: it asks another agent, with the tried fingerprints.
                var tried = lastOutcome?.Attempts.Where(a => !a.Verified).Select(a => $"{a.Method}: {a.Code ?? a.State.ToString().ToLowerInvariant()} [{a.Fingerprint}]").ToList() ?? new List<string>();
                string helper = await _system.SendHelpRequestAsync(this, Profile.Leader ?? "Chef", blockDetail, ct, tried).ConfigureAwait(false);
                lock (_sync) { _waitingOn = helper; _updated = DateTimeOffset.UtcNow; }
                SetState("WaitingOnAgent", $"Waiting for help from {helper}: {blockDetail}", false, helper);
                return;
            }

            if (isChef && decision.FormTeam != null)
            {
                try
                {
                    await _system.CreateTeamAsync(decision.FormTeam, this, ct).ConfigureAwait(false);
                }
                catch (Exception e) when (e is not OperationCanceledException)
                {
                    turnStatus = "failed";
                    string message = "I could not form the team: " + e.Message;
                    if (userEnv?.Reply == null) _system.EmitUser(message); else replyText = message;
                    SetState("Idle", "", false);
                    if (replyText != null) userEnv!.Reply?.TrySetResult(replyText);
                    return;
                }
            }

            // Messages and delegations are posted without waiting for the receivers.
            foreach (var delegation in delegations)
                await _system.AssignDelegationAsync(this, delegation, ct).ConfigureAwait(false);
            foreach (var message in outgoing)
                await _system.SendOutgoingAsync(this, message, ct).ConfigureAwait(false);

            string finalText = !string.IsNullOrWhiteSpace(decision.Final) ? decision.Final!.Trim() : (decision.Say ?? "").Trim();
            string turnSummary = !string.IsNullOrWhiteSpace(finalText) ? finalText : (decision.Say ?? "").Trim();
            if (turnSummary.Length == 0 && decision.FormTeam != null) turnSummary = $"Team formed with {decision.FormTeam.Leader} as leader.";
            if (turnSummary.Length == 0 && actions.Count > 0) turnSummary = "Actions verified: " + string.Join("; ", actions.Select(a => a.Method));
            if (turnSummary.Length > 2500) turnSummary = turnSummary[..2500];

            if (decision.Done)
            {
                if (string.IsNullOrWhiteSpace(finalText)) finalText = string.IsNullOrWhiteSpace(decision.Say) ? "Done." : decision.Say.Trim();
                if (isChef)
                {
                    // Direct chat replies travel back through the AskChefAsync result; only unprompted updates are broadcast.
                    if (userEnv?.Reply == null) _system.EmitUser(finalText);
                    else replyText = string.IsNullOrWhiteSpace(decision.Say) ? finalText : decision.Say.Trim();
                    await _system.Memory.AddShortTermAsync(session, "private", Name, "assistant", finalText, ct).ConfigureAwait(false);
                    await RememberResultAsync(session, finalText, ct).ConfigureAwait(false);
                    if (checkpointStore != null && checkpoint != null)
                    {
                        checkpoint.Status = "completed";
                        checkpoint.Note = "";
                        checkpointStore.Save(checkpoint);
                    }
                }
                else
                {
                    string to = _replyTo ?? Profile.Leader ?? "Chef";
                    await _system.SendResultAsync(this, to, finalText, TaskId, _lastVerified, ct).ConfigureAwait(false);
                    if (!string.IsNullOrWhiteSpace(_lastVerified))
                        finalText = $"{finalText}\n[verified: {_lastVerified}]";
                    await RememberResultAsync(session, finalText, ct).ConfigureAwait(false);
                }
                SetState("Idle", "", false, "");
            }
            else
            {
                if (isChef)
                {
                    string reply = decision.AskUser ?? (!string.IsNullOrWhiteSpace(decision.Say) ? decision.Say.Trim()
                        : (decision.FormTeam != null ? $"Team formed. {decision.FormTeam.Leader} leads it and will report back." : "Working on it."));
                    if (userEnv?.Reply != null) replyText = reply;
                    else if (!string.IsNullOrWhiteSpace(decision.Say)) _system.EmitUser(decision.Say.Trim());
                    if (userEnv != null) await _system.Memory.AddShortTermAsync(session, "private", Name, "assistant", reply, ct).ConfigureAwait(false);
                }
                SetState("Idle", delegations.Count > 0 ? "Delegated work" : (outgoing.Count > 0 ? "Sent messages" : ""), false, "");
            }

            // Each agent keeps its own short-term trace, separate from the shared conversation.
            if (!isChef && turnSummary.Length > 0)
            {
                if (evidenceNotes.Count > 0)
                {
                    turnSummary += "\nWork notes: " + string.Join("; ", evidenceNotes);
                    if (turnSummary.Length > 2500) turnSummary = turnSummary[..2500];
                }
                try { await _system.Memory.AddShortTermAsync("agent:" + Name, Profile.TeamId ?? "private", Name, "assistant", turnSummary, ct).ConfigureAwait(false); } catch { }
            }
            if (replyText != null) userEnv?.Reply?.TrySetResult(replyText);
            }
            catch
            {
                turnStatus = "failed";
                throw;
            }
            finally
            {
                TaskUsageScope.End(outerUsageScope);
                await RecordTurnUsageAsync(batch, userEnv, userText, usageScope, usageWatch.Elapsed.TotalSeconds, usageStartedAt, turnStatus).ConfigureAwait(false);
            }
        }

        /// <summary>K12: sends the finished turn to the task metric store when the switch is on. Never fails the turn.</summary>
        private async Task RecordTurnUsageAsync(List<AgentEnvelope> batch, AgentEnvelope? userEnv, string? userText, TaskUsageScope usage, double durationS, DateTimeOffset startedAt, string status)
        {
            if (!_system.FeatureOn("K12") || _system._usageSink is null) return;
            var snapshot = usage.Snapshot();
            bool taskTurn = userEnv != null || batch.Any(e => e.Message.Kind is "task.assign" or "help.request");
            bool otherModelWork = snapshot.ModelCalls > 0 && batch.Any(e => e.Message.Kind != "status.query");
            if (!taskTurn && !otherModelWork) return;
            string label;
            if (userEnv != null) label = CleanText(userText, 120);
            else
            {
                var taskEnv = batch.FirstOrDefault(e => e.Message.Kind == "task.assign");
                label = taskEnv is null ? "" : CleanText(Str(taskEnv.Message.Payload, "title"), 120);
                if (label.Length == 0 && taskEnv is not null) label = CleanText(Str(taskEnv.Message.Payload, "goal"), 120);
                if (label.Length == 0) label = CleanText(batch[0].Message.Kind + " from " + batch[0].Message.From, 120);
            }
            if (label.Length == 0) label = "Turn";
            string taskId = userEnv?.Message.TaskId ?? batch.FirstOrDefault(e => !string.IsNullOrWhiteSpace(e.Message.TaskId))?.Message.TaskId ?? "";
            var record = new TaskUsageRecord(label, Name, status, taskId,
                startedAt.ToUnixTimeMilliseconds() / 1000.0, DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() / 1000.0,
                Math.Max(0, durationS), snapshot.ModelCalls, snapshot.InputTokens, snapshot.OutputTokens, snapshot.CostUsd);
            await _system.RecordUsageAsync(record).ConfigureAwait(false);
        }

        private static string CleanText(string? text, int max)
        {
            string clean = (text ?? "").Replace("\r", " ").Replace("\n", " ").Trim();
            return clean.Length > max ? clean[..max] : clean;
        }

        private static long EstimateTokens(PlannedAction action, ActionOutcome outcome)
        {
            long chars = (action.Target?.Length ?? 0) + (outcome.Detail?.Length ?? 0) + (outcome.Summary?.Length ?? 0);
            if (action.Args is not null)
                foreach (var pair in action.Args) chars += (pair.Key?.Length ?? 0) + (pair.Value?.ToString()?.Length ?? 0);
            return Math.Max(1, chars / 4);
        }

        private async Task RememberResultAsync(string session, string finalText, CancellationToken ct)
        {
            if (string.IsNullOrWhiteSpace(finalText)) return;
            string ns = Profile.TeamId != null ? "team:" + Profile.TeamId : "shared";
            string content = $"Result from {Name} ({Profile.Role}): {finalText}";
            if (content.Length > 4000) content = content[..4000];
            try { await _system.Memory.RememberAsync(ns, $"result:{Name}:{Guid.NewGuid():N}", content, "agent-result " + Profile.Role, 0.4, Name, ct).ConfigureAwait(false); } catch { }
            // E1: keep a dated episode of what happened, separate from long-term facts.
            try { await _system.Memory.AddEpisodeAsync(ns, Name, "result", $"Result from {Name}", finalText, "agent-result " + Profile.Role, ct).ConfigureAwait(false); } catch { }
        }
    }
}
