#include "ScopedInputMappingComponent.h"
#include "EnhancedInputSubsystems.h"
#include "Engine/LocalPlayer.h"
#include "GameFramework/Pawn.h"
#include "GameFramework/PlayerController.h"
#include "InputMappingContext.h"
#include "Modules/ModuleManager.h"

IMPLEMENT_MODULE(FDefaultModuleImpl, UnrealCodexInput)

void UScopedInputMappingComponent::BeginPlay()
{
    Super::BeginPlay();
    if (APawn* Pawn = Cast<APawn>(GetOwner()))
    {
        Pawn->ReceiveControllerChangedDelegate.AddDynamic(this, &UScopedInputMappingComponent::ControllerChanged);
        Pawn->ReceiveRestartedDelegate.AddDynamic(this, &UScopedInputMappingComponent::RefreshMapping);
        RefreshMapping(Pawn);
    }
}

void UScopedInputMappingComponent::ControllerChanged(APawn* Pawn, AController*, AController*)
{
    RefreshMapping(Pawn);
}

void UScopedInputMappingComponent::RefreshMapping(APawn* Pawn)
{
    APlayerController* Controller = Cast<APlayerController>(Pawn->GetController());
    ULocalPlayer* Player = Controller ? Controller->GetLocalPlayer() : nullptr;
    UEnhancedInputLocalPlayerSubsystem* Subsystem =
        Player ? Player->GetSubsystem<UEnhancedInputLocalPlayerSubsystem>() : nullptr;
    if (AppliedTo.Get() != Subsystem)
    {
        RemoveOwnedMapping();
    }
    // Never claim a mapping that another system already installed.
    if (Subsystem && MappingContext && !Subsystem->HasMappingContext(MappingContext))
    {
        Subsystem->AddMappingContext(MappingContext, Priority);
        AppliedTo = Subsystem;
    }
}

void UScopedInputMappingComponent::RemoveOwnedMapping()
{
    if (AppliedTo.IsValid() && MappingContext)
    {
        AppliedTo->RemoveMappingContext(MappingContext);
    }
    AppliedTo.Reset();
}

void UScopedInputMappingComponent::EndPlay(const EEndPlayReason::Type EndPlayReason)
{
    if (APawn* Pawn = Cast<APawn>(GetOwner()))
    {
        Pawn->ReceiveControllerChangedDelegate.RemoveDynamic(this, &UScopedInputMappingComponent::ControllerChanged);
        Pawn->ReceiveRestartedDelegate.RemoveDynamic(this, &UScopedInputMappingComponent::RefreshMapping);
    }
    RemoveOwnedMapping();
    Super::EndPlay(EndPlayReason);
}
