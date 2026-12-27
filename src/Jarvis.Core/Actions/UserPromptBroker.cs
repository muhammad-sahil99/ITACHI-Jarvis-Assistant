using System.Collections.Concurrent;

namespace Jarvis.Core.Actions;

/// <summary>A structured question for the user (H5: one-time code). The answer never goes to the model.</summary>
public sealed record UserPromptRequest(string Id, string Agent, string Kind, string Title, string Message, string Target = "");

public interface IUserPromptPolicy
{
    Task<string?> AskAsync(UserPromptRequest prompt, CancellationToken ct = default);
}

/// <summary>Test and headless helper: no user is present, so no answer is given.</summary>
public sealed class NoUserPromptPolicy : IUserPromptPolicy
{
    public Task<string?> AskAsync(UserPromptRequest prompt, CancellationToken ct = default) => Task.FromResult<string?>(null);
}

/// <summary>
/// Sends a prompt to the UI and waits for the user's answer. With no UI
/// listening, the answer is null: nothing is submitted and the action stops.
/// </summary>
public sealed class UserPromptBroker : IUserPromptPolicy
{
    private readonly ConcurrentDictionary<string, TaskCompletionSource<string?>> _waiting = new();

    public event Action<UserPromptRequest>? Requested;
    public event Action<string, bool>? Resolved;

    public async Task<string?> AskAsync(UserPromptRequest prompt, CancellationToken ct = default)
    {
        var waiter = new TaskCompletionSource<string?>(TaskCreationOptions.RunContinuationsAsynchronously);
        _waiting[prompt.Id] = waiter;
        var handler = Requested;
        if (handler is null)
        {
            _waiting.TryRemove(prompt.Id, out _);
            return null;
        }
        try
        {
            handler(prompt);
            return await waiter.Task.WaitAsync(ct).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            _waiting.TryRemove(prompt.Id, out _);
            throw;
        }
    }

    public bool Resolve(string id, string? answer)
    {
        if (!_waiting.TryRemove(id, out var waiter)) return false;
        string? clean = string.IsNullOrWhiteSpace(answer) ? null : answer.Trim();
        waiter.TrySetResult(clean);
        try { Resolved?.Invoke(id, clean is not null); } catch { }
        return true;
    }

    public int PendingCount => _waiting.Count;
}
