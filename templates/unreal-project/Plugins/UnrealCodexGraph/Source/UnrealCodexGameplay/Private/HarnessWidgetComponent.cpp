#include "HarnessWidgetComponent.h"
#include "Blueprint/UserWidget.h"
#include "Components/TextBlock.h"
#include "GameFramework/PlayerController.h"
#include "GameFramework/Pawn.h"
#include "Kismet/GameplayStatics.h"
#include "Engine/World.h"

void UHarnessWidgetComponent::BeginPlay()
{
    Super::BeginPlay();
    if (bShowAtStart) ShowWidget();
}

void UHarnessWidgetComponent::EndPlay(const EEndPlayReason::Type Reason)
{
    HideWidget();
    Instance = nullptr;
    Super::EndPlay(Reason);
}

bool UHarnessWidgetComponent::ShowWidget()
{
    if (!GetWorld() || !GetWorld()->IsGameWorld() || !WidgetClass) return false;
    APlayerController* PC = Cast<APlayerController>(GetOwner());
    if (APawn* Pawn = Cast<APawn>(GetOwner())) PC = Cast<APlayerController>(Pawn->GetController());
    else if (!PC) PC = UGameplayStatics::GetPlayerController(GetWorld(), 0);
    if (!PC || !PC->IsLocalController()) return false;
    if (!Instance) Instance = CreateWidget<UUserWidget>(PC, WidgetClass);
    return Instance && (Instance->IsInViewport() || Instance->AddToPlayerScreen(Layer));
}

void UHarnessWidgetComponent::HideWidget()
{
    if (Instance) Instance->RemoveFromParent();
}

bool UHarnessWidgetComponent::SetLabel(FName WidgetName, const FText& Value)
{
    if (!Instance) return false;
    UTextBlock* Label = Cast<UTextBlock>(Instance->GetWidgetFromName(WidgetName));
    if (!Label) return false;
    Label->SetText(Value);
    return true;
}
