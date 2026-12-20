#pragma once

#include "CoreMinimal.h"
#include "Components/ActorComponent.h"
#include "ScopedInputMappingComponent.generated.h"

class UInputMappingContext;
class UEnhancedInputLocalPlayerSubsystem;
class APawn;
class AController;

/** Applies an asset only while the owning pawn has a local player. */
UCLASS(ClassGroup=(Input), meta=(BlueprintSpawnableComponent))
class UNREALCODEXINPUT_API UScopedInputMappingComponent : public UActorComponent
{
    GENERATED_BODY()

public:
    UPROPERTY(EditDefaultsOnly, BlueprintReadOnly, Category="Input")
    TObjectPtr<UInputMappingContext> MappingContext;

    UPROPERTY(EditDefaultsOnly, BlueprintReadOnly, Category="Input")
    int32 Priority = 0;

protected:
    virtual void BeginPlay() override;
    virtual void EndPlay(const EEndPlayReason::Type EndPlayReason) override;

private:
    UFUNCTION()
    void ControllerChanged(APawn* Pawn, AController* OldController, AController* NewController);

    UFUNCTION()
    void RefreshMapping(APawn* Pawn);

    void RemoveOwnedMapping();
    TWeakObjectPtr<UEnhancedInputLocalPlayerSubsystem> AppliedTo;
};
