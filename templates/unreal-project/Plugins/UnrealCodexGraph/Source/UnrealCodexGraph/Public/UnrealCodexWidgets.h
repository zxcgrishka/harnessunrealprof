#pragma once
#include "CoreMinimal.h"
#include "Kismet/BlueprintFunctionLibrary.h"
#include "UnrealCodexWidgets.generated.h"

UCLASS()
class UNREALCODEXGRAPH_API UUnrealCodexWidgets : public UBlueprintFunctionLibrary
{
    GENERATED_BODY()
public:
    UFUNCTION(BlueprintCallable, Category="Unreal Codex|Widgets")
    static FString Inspect(const FString& BlueprintPath);
    UFUNCTION(BlueprintCallable, Category="Unreal Codex|Widgets")
    static FString Apply(const FString& BlueprintPath, const FString& OperationsJson);
};
