#include "UnrealCodexBehavior.h"
#include "Engine/World.h"
#include "UObject/UnrealType.h"
#include "UObject/StructOnScope.h"
#include "Serialization/JsonSerializer.h"
#include "Dom/JsonObject.h"
#include "Blueprint/UserWidget.h"

UObject* UUnrealCodexBehavior::FindNamedWidget(UObject* Owner, FName WidgetName)
{
    UUserWidget* Widget = Cast<UUserWidget>(Owner);
    return IsValid(Widget) ? Widget->GetWidgetFromName(WidgetName) : nullptr;
}

FString UUnrealCodexBehavior::InvokePlayEvent(UObject* Target, const FString& EventName, const FString& ArgumentsJson)
{
    auto Error = [](const FString& Message) {
        TSharedRef<FJsonObject> Result = MakeShared<FJsonObject>();
        Result->SetBoolField(TEXT("success"), false);
        Result->SetStringField(TEXT("error"), Message);
        FString Text;
        FJsonSerializer::Serialize(Result, TJsonWriterFactory<>::Create(&Text));
        return Text;
    };
    UWorld* World = IsValid(Target) ? Target->GetWorld() : nullptr;
    if (!World || (World->WorldType != EWorldType::PIE && World->WorldType != EWorldType::Game))
        return Error(TEXT("Event stimulus requires an isolated Play world"));
    UFunction* Function = Target->FindFunction(FName(*EventName));
    const bool StateSignal = Function && EventName == TEXT("SendSignal")
        && Function->GetOwnerClass()->GetPathName() == TEXT("/Script/UnrealCodexGameplay.HarnessStateComponent");
    if (!Function || Function->HasAnyFunctionFlags(FUNC_Net | FUNC_Exec | FUNC_Delegate)
        || Function->HasMetaData(TEXT("Latent"))
        || (!StateSignal && (Function->HasAnyFunctionFlags(FUNC_Native) || !Function->HasAnyFunctionFlags(FUNC_BlueprintEvent))))
        return Error(TEXT("Only local Blueprint events and HarnessStateComponent.SendSignal are permitted"));
    TSharedPtr<FJsonObject> Args;
    if (!FJsonSerializer::Deserialize(TJsonReaderFactory<>::Create(ArgumentsJson), Args) || !Args.IsValid())
        return Error(TEXT("Expected JSON arguments object"));
    FStructOnScope Parameters(Function);
    int32 Count = 0;
    FBoolProperty* ReturnBool = nullptr;
    for (TFieldIterator<FProperty> It(Function); It && It->HasAnyPropertyFlags(CPF_Parm); ++It)
    {
        FProperty* Property = *It;
        if (Property->HasAnyPropertyFlags(CPF_ReturnParm))
        {
            ReturnBool = CastField<FBoolProperty>(Property);
            if (!StateSignal || !ReturnBool) return Error(TEXT("Event return parameters are unsupported"));
            continue;
        }
        if (Property->HasAnyPropertyFlags(CPF_OutParm | CPF_ReferenceParm))
            return Error(TEXT("Event reference and output arguments are unsupported"));
        const auto Field = Args->TryGetField(Property->GetName());
        const TSharedPtr<FJsonValue>* Value = Field.IsValid() ? &Field : nullptr;
        if (!Value) return Error(TEXT("Missing argument ") + Property->GetName());
        void* Address = Property->ContainerPtrToValuePtr<void>(Parameters.GetStructMemory());
        if (FBoolProperty* Bool = CastField<FBoolProperty>(Property))
        {
            if ((*Value)->Type != EJson::Boolean) return Error(TEXT("Expected boolean argument"));
            Bool->SetPropertyValue(Address, (*Value)->AsBool());
        }
        else if (FNumericProperty* Numeric = CastField<FNumericProperty>(Property))
        {
            if ((*Value)->Type != EJson::Number || !FMath::IsFinite((*Value)->AsNumber()))
                return Error(TEXT("Expected finite numeric argument"));
            const double Number = (*Value)->AsNumber();
            if (Numeric->IsInteger())
            {
                if (FMath::FloorToDouble(Number) != Number || Number < MIN_int32 || Number > MAX_int32)
                    return Error(TEXT("Integer event arguments must fit int32"));
                Numeric->SetIntPropertyValue(Address, static_cast<int64>(Number));
            }
            else Numeric->SetFloatingPointPropertyValue(Address, Number);
        }
        else if (FStrProperty* String = CastField<FStrProperty>(Property))
        {
            if ((*Value)->Type != EJson::String) return Error(TEXT("Expected string argument"));
            String->SetPropertyValue(Address, (*Value)->AsString());
        }
        else if (FNameProperty* Name = CastField<FNameProperty>(Property))
        {
            if ((*Value)->Type != EJson::String) return Error(TEXT("Expected name argument"));
            Name->SetPropertyValue(Address, FName(*(*Value)->AsString()));
        }
        else return Error(TEXT("Unsupported event argument type"));
        ++Count;
    }
    if (Args->Values.Num() != Count) return Error(TEXT("Unknown event arguments"));
    Target->ProcessEvent(Function, Parameters.GetStructMemory());
    TSharedRef<FJsonObject> Result = MakeShared<FJsonObject>();
    Result->SetBoolField(TEXT("success"), true);
    if (ReturnBool)
        Result->SetBoolField(TEXT("accepted"), ReturnBool->GetPropertyValue_InContainer(Parameters.GetStructMemory()));
    FString Text;
    FJsonSerializer::Serialize(Result, TJsonWriterFactory<>::Create(&Text));
    return Text;
}
