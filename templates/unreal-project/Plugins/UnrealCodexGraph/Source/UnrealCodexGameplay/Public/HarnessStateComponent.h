#pragma once

#include "CoreMinimal.h"
#include "Components/ActorComponent.h"
#include "HarnessStateComponent.generated.h"

USTRUCT(BlueprintType)
struct UNREALCODEXGAMEPLAY_API FHarnessTransition
{
    GENERATED_BODY()

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition")
    FName Source;

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition")
    FName Signal;

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition")
    FName Target;

    /** A positive interval schedules this signal upon entering Source. */
    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition", meta=(ClampMin="0"))
    float Delay = 0.f;

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition")
    TArray<FName> RequiredFlags;

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition")
    TArray<FName> BlockedFlags;

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition")
    TArray<FName> SetFlags;

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category="Transition")
    TArray<FName> ClearFlags;
};

DECLARE_DYNAMIC_MULTICAST_DELEGATE_ThreeParams(FHarnessStateChanged, FName, Previous, FName, Current, FName, Signal);

UCLASS(ClassGroup=(Gameplay), meta=(BlueprintSpawnableComponent))
class UNREALCODEXGAMEPLAY_API UHarnessStateComponent : public UActorComponent
{
    GENERATED_BODY()

public:
    UPROPERTY(EditAnywhere, BlueprintReadOnly, Category="State")
    FName InitialState;

    UPROPERTY(EditAnywhere, BlueprintReadOnly, Category="State")
    TArray<FHarnessTransition> Transitions;

    UPROPERTY(EditAnywhere, BlueprintReadOnly, Category="State")
    TArray<FName> InitialFlags;

    UPROPERTY(Transient, BlueprintReadOnly, Category="State")
    FName CurrentState;

    UPROPERTY(Transient, BlueprintReadOnly, Category="State")
    FName LastSignal;

    UPROPERTY(Transient, BlueprintReadOnly, Category="State")
    int32 TransitionCount = 0;

    UPROPERTY(Transient, BlueprintReadOnly, Category="State")
    TArray<FName> Flags;

    UPROPERTY(BlueprintAssignable, Category="State")
    FHarnessStateChanged OnStateChanged;

    UFUNCTION(BlueprintCallable, Category="State")
    bool SendSignal(FName Signal);

    UFUNCTION(BlueprintCallable, Category="State")
    void ResetState();

    UFUNCTION(BlueprintCallable, Category="State")
    void SetFlag(FName Flag, bool Enabled);

    UFUNCTION(BlueprintPure, Category="State")
    bool CanTransition(FName Signal) const;

protected:
    virtual void BeginPlay() override;
    virtual void EndPlay(const EEndPlayReason::Type EndPlayReason) override;

private:
    const FHarnessTransition* Resolve(FName Signal) const;
    void Schedule();
    FTimerHandle Pending;
    bool bDispatching = false;
};
