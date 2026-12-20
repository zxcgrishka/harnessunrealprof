#pragma once
#include "CoreMinimal.h"
#include "Kismet/BlueprintFunctionLibrary.h"
#include "UnrealCodexBehavior.generated.h"

UCLASS()
class UNREALCODEXGRAPH_API UUnrealCodexBehavior : public UBlueprintFunctionLibrary
{
    GENERATED_BODY()
public:
    UFUNCTION(BlueprintCallable, Category="Harness")
    static UObject* FindNamedWidget(UObject* Owner, FName WidgetName);

    UFUNCTION(BlueprintCallable, Category="Harness")
    static FString InvokePlayEvent(UObject* Target, const FString& EventName, const FString& ArgumentsJson);
};
