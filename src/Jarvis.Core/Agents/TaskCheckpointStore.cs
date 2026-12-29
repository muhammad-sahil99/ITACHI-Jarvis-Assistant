using System.Text.Json;

namespace Jarvis.Core.Agents;

/// <summary>J5: one action step that passed its read-back check.</summary>
public sealed class CheckpointStep
{
    public string Method { get; set; } = "";
    public string Target { get; set; } = "";
    public string Risk { get; set; } = "";
    public string Detail { get; set; } = "";
    public DateTimeOffset VerifiedAt { get; set; }
}

/// <summary>J5: a saved task with its goal and the steps that were verified so far.</summary>
public sealed class TaskCheckpoint
{
    public string Id { get; set; } = "";
    public string Goal { get; set; } = "";
    public string Session { get; set; } = "main";
    /// <summary>in_progress, blocked, paused or completed.</summary>
    public string Status { get; set; } = "in_progress";
    public string LastVerified { get; set; } = "";
    public string Note { get; set; } = "";
    public DateTimeOffset CreatedAt { get; set; }
    public DateTimeOffset UpdatedAt { get; set; }
    public List<CheckpointStep> Steps { get; set; } = new();
}

/// <summary>
/// J5: task checkpoints saved to checkpoints.json. The Chef turn appends a step only
/// after the action read-back passed; a new turn resumes from those verified steps.
/// A damaged file is moved aside (never overwritten) so old checkpoints are kept.
/// </summary>
public sealed class TaskCheckpointStore
{
    private const int MaxCheckpoints = 50;
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        WriteIndented = true,
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        PropertyNameCaseInsensitive = true,
    };
    private readonly object _sync = new();
    private readonly string _path;

    public TaskCheckpointStore(string path) => _path = System.IO.Path.GetFullPath(path);
    public string FilePath => _path;

    private List<TaskCheckpoint> ReadUnsafe()
    {
        if (!File.Exists(_path)) return new List<TaskCheckpoint>();
        try
        {
            var items = JsonSerializer.Deserialize<List<TaskCheckpoint>>(File.ReadAllText(_path), JsonOptions);
            return items ?? new List<TaskCheckpoint>();
        }
        catch (JsonException)
        {
            string aside = _path + ".corrupt-" + DateTimeOffset.UtcNow.ToString("yyyyMMddHHmmss") + ".json";
            try { File.Move(_path, aside, true); } catch { }
            return new List<TaskCheckpoint>();
        }
    }

    private void WriteUnsafe(List<TaskCheckpoint> items)
    {
        Directory.CreateDirectory(System.IO.Path.GetDirectoryName(_path)!);
        string tmp = _path + ".tmp";
        File.WriteAllText(tmp, JsonSerializer.Serialize(items, JsonOptions));
        File.Move(tmp, _path, true);
    }

    public TaskCheckpoint Save(TaskCheckpoint checkpoint)
    {
        checkpoint.UpdatedAt = DateTimeOffset.UtcNow;
        lock (_sync)
        {
            var all = ReadUnsafe();
            int index = all.FindIndex(c => c.Id.Equals(checkpoint.Id, StringComparison.OrdinalIgnoreCase));
            if (index >= 0) all[index] = checkpoint;
            else all.Add(checkpoint);
            if (all.Count > MaxCheckpoints) all = all.OrderByDescending(c => c.UpdatedAt).Take(MaxCheckpoints).ToList();
            WriteUnsafe(all);
        }
        return checkpoint;
    }

    public TaskCheckpoint? Get(string? id)
    {
        if (string.IsNullOrWhiteSpace(id)) return null;
        lock (_sync) return ReadUnsafe().FirstOrDefault(c => c.Id.Equals(id.Trim(), StringComparison.OrdinalIgnoreCase));
    }

    public IReadOnlyList<TaskCheckpoint> List()
    {
        lock (_sync) return ReadUnsafe().OrderByDescending(c => c.UpdatedAt).ToList();
    }

    public TaskCheckpoint? LatestUnfinished()
    {
        lock (_sync) return ReadUnsafe().Where(c => !string.Equals(c.Status, "completed", StringComparison.OrdinalIgnoreCase))
            .OrderByDescending(c => c.UpdatedAt).FirstOrDefault();
    }

    public bool Remove(string id)
    {
        lock (_sync)
        {
            var all = ReadUnsafe();
            int removed = all.RemoveAll(c => c.Id.Equals(id, StringComparison.OrdinalIgnoreCase));
            if (removed > 0) WriteUnsafe(all);
            return removed > 0;
        }
    }
}
