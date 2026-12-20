#pragma once
#include "CoreMinimal.h"
#include "Components/ActorComponent.h"
#include "HarnessWidgetComponent.generated.h"

class UUserWidget;

/** Present UI for this actor's local player. No viewport changes during editor construction. */
UCLASS(ClassGroup=(UI), meta=(BlueprintSpawnableComponent))
class UNREALCODEXGAMEPLAY_API UHarnessWidgetComponent : public UActorComponent
{
    GENERATED_BODY()
public:
    UPROPERTY(EditAnywhere, BlueprintReadOnly, Category="UI")
    TSubclassOf<UUserWidget> WidgetClass;

    UPROPERTY(EditAnywhere, BlueprintReadOnly, Category="UI")
    int32 Layer = 0;

    UPROPERTY(EditAnywhere, BlueprintReadOnly, Category="UI")
    bool bShowAtStart = true;

    UPROPERTY(Transient, BlueprintReadOnly, Category="UI")
    TObjectPtr<UUserWidget> Instance;

    UFUNCTION(BlueprintCallable, Category="UI")
    bool ShowWidget();

    UFUNCTION(BlueprintCallable, Category="UI")
    void HideWidget();

    UFUNCTION(BlueprintCallable, Category="UI")
    bool SetLabel(FName WidgetName, const FText& Value);

protected:
    virtual void BeginPlay() override;
    virtual void EndPlay(const EEndPlayReason::Type EndPlayReason) override;
};
