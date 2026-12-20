#include "HarnessStateComponent.h"
#include "Engine/World.h"
#include "TimerManager.h"
#include "Modules/ModuleManager.h"

IMPLEMENT_MODULE(FDefaultModuleImpl, UnrealCodexGameplay)

void UHarnessStateComponent::BeginPlay()
{
    Super::BeginPlay();
    ResetState();
}

void UHarnessStateComponent::EndPlay(const EEndPlayReason::Type EndPlayReason)
{
    GetWorld()->GetTimerManager().ClearTimer(Pending);
    Super::EndPlay(EndPlayReason);
}

void UHarnessStateComponent::Schedule()
{
    if (!GetWorld() || !GetWorld()->IsGameWorld()) return;
    FTimerManager& Timers = GetWorld()->GetTimerManager();
    Timers.ClearTimer(Pending);
    for (const FHarnessTransition& Rule : Transitions)
    {
        if (Rule.Source == CurrentState && Rule.Delay > 0.f)
        {
            Timers.SetTimer(Pending, FTimerDelegate::CreateWeakLambda(this,
                [this, Signal = Rule.Signal]() { SendSignal(Signal); }), Rule.Delay, false);
            break;
        }
    }
}

void UHarnessStateComponent::ResetState()
{
    if (bDispatching) return;
    TGuardValue<bool> Guard(bDispatching, true);
    const FName Previous = CurrentState;
    CurrentState = InitialState;
    Flags = InitialFlags;
    TransitionCount = 0;
    LastSignal = NAME_None;
    Schedule();
    OnStateChanged.Broadcast(Previous, CurrentState, LastSignal);
}

void UHarnessStateComponent::SetFlag(FName Flag, bool Enabled)
{
    if (Flag.IsNone()) return;
    if (Enabled) Flags.AddUnique(Flag);
    else Flags.Remove(Flag);
}

const FHarnessTransition* UHarnessStateComponent::Resolve(FName Signal) const
{
    if (Signal.IsNone() || CurrentState.IsNone()) return nullptr;
    for (const FHarnessTransition& Rule : Transitions)
    {
        if (Rule.Source != CurrentState || Rule.Signal != Signal || Rule.Target.IsNone()) continue;
        for (FName Flag : Rule.RequiredFlags) if (!Flags.Contains(Flag)) return nullptr;
        for (FName Flag : Rule.BlockedFlags) if (Flags.Contains(Flag)) return nullptr;
        return &Rule;
    }
    return nullptr;
}

bool UHarnessStateComponent::CanTransition(FName Signal) const
{
    return Resolve(Signal) != nullptr;
}

bool UHarnessStateComponent::SendSignal(FName Signal)
{
    if (bDispatching) return false;
    const FHarnessTransition* Rule = Resolve(Signal);
    if (!Rule) return false;
    TGuardValue<bool> Guard(bDispatching, true);
    const FName Previous = CurrentState;
    for (FName Flag : Rule->ClearFlags) SetFlag(Flag, false);
    for (FName Flag : Rule->SetFlags) SetFlag(Flag, true);
    LastSignal = Signal;
    CurrentState = Rule->Target;
    ++TransitionCount;
    Schedule();
    OnStateChanged.Broadcast(Previous, CurrentState, Signal);
    return true;
}
