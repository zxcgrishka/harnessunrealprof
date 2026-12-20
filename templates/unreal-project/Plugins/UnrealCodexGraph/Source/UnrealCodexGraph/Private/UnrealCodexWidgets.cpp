#include "UnrealCodexWidgets.h"
#include "WidgetBlueprint.h"
#include "Blueprint/WidgetTree.h"
#include "Components/Widget.h"
#include "Components/PanelWidget.h"
#include "Components/PanelSlot.h"
#include "Dom/JsonObject.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "JsonObjectConverter.h"
#include "Kismet2/BlueprintEditorUtils.h"
#include "ScopedTransaction.h"
#include "UObject/UnrealType.h"
#include "UObject/UObjectHash.h"

namespace CodexWidgets
{
FString Json(const TSharedRef<FJsonObject>& Object)
{
    FString Text;
    auto Writer = TJsonWriterFactory<>::Create(&Text);
    FJsonSerializer::Serialize(Object, Writer);
    return Text;
}
FString Error(const FString& Message)
{
    auto Result = MakeShared<FJsonObject>();
    Result->SetBoolField(TEXT("success"), false);
    Result->SetStringField(TEXT("error"), Message);
    return Json(Result);
}
UWidgetBlueprint* Load(const FString& Path)
{
    if (!Path.StartsWith(TEXT("/Game/")) || Path.Contains(TEXT(":"))) return nullptr;
    return LoadObject<UWidgetBlueprint>(nullptr, *Path);
}
TArray<UWidget*> Widgets(UWidgetTree* Tree)
{
    TArray<UWidget*> Result;
    if (Tree) Tree->GetAllWidgets(Result);
    return Result;
}
TSharedRef<FJsonObject> Properties(UObject* Object)
{
    auto Result = MakeShared<FJsonObject>();
    if (!Object) return Result;
    for (TFieldIterator<FProperty> It(Object->GetClass()); It; ++It)
    {
        FProperty* Property = *It;
        if (!Property->HasAnyPropertyFlags(CPF_Edit) || Property->HasAnyPropertyFlags(CPF_Transient | CPF_EditConst)
            || Property->IsA<FObjectPropertyBase>()) continue;
        auto Value = FJsonObjectConverter::UPropertyToJsonValue(Property, Property->ContainerPtrToValuePtr<void>(Object));
        if (Value.IsValid()) Result->SetField(Property->GetName(), Value);
    }
    return Result;
}
FString Set(UObject* Object, const TSharedPtr<FJsonObject>& Values)
{
    if (!Object) return TEXT("No target object for properties");
    for (const auto& Pair : Values->Values)
    {
        FProperty* Property = nullptr;
        for (TFieldIterator<FProperty> It(Object->GetClass()); It; ++It)
        {
            if (It->GetName().Equals(*Pair.Key, ESearchCase::IgnoreCase)) { Property = *It; break; }
        }
        if (!Property || Property->IsA<FObjectPropertyBase>() || !Property->HasAnyPropertyFlags(CPF_Edit)
            || Property->HasAnyPropertyFlags(CPF_Transient | CPF_EditConst))
            return FString(TEXT("Property is unknown or not editable: ")) + *Pair.Key;
        FText Failure;
        if (!FJsonObjectConverter::JsonValueToUProperty(Pair.Value, Property,
            Property->ContainerPtrToValuePtr<void>(Object), 0, 0, true, &Failure))
            return FString(TEXT("Invalid property ")) + *Pair.Key + TEXT(": ") + Failure.ToString();
    }
    return FString();
}
TSharedRef<FJsonObject> Describe(UWidgetBlueprint* Blueprint)
{
    auto Result = MakeShared<FJsonObject>();
    Result->SetBoolField(TEXT("success"), true);
    Result->SetStringField(TEXT("blueprint"), Blueprint->GetPathName());
    UWidgetTree* Tree = Blueprint->WidgetTree;
    Result->SetStringField(TEXT("root"), Tree && Tree->RootWidget ? Tree->RootWidget->GetName() : TEXT(""));
    TArray<TSharedPtr<FJsonValue>> Rows;
    for (UWidget* Widget : Widgets(Tree))
    {
        auto Row = MakeShared<FJsonObject>();
        Row->SetStringField(TEXT("name"), Widget->GetName());
        Row->SetStringField(TEXT("class"), Widget->GetClass()->GetPathName());
        Row->SetStringField(TEXT("parent"), Widget->GetParent() ? Widget->GetParent()->GetName() : TEXT(""));
        Row->SetBoolField(TEXT("is_variable"), Widget->bIsVariable);
        Row->SetObjectField(TEXT("properties"), Properties(Widget));
        TArray<TSharedPtr<FJsonValue>> Children;
        if (UPanelWidget* Panel = Cast<UPanelWidget>(Widget))
            for (int32 Index = 0; Index < Panel->GetChildrenCount(); ++Index)
                Children.Add(MakeShared<FJsonValueString>(Panel->GetChildAt(Index)->GetName()));
        Row->SetArrayField(TEXT("children"), Children);
        auto Slot = MakeShared<FJsonObject>();
        Slot->SetStringField(TEXT("class"), Widget->Slot ? Widget->Slot->GetClass()->GetPathName() : TEXT(""));
        Slot->SetObjectField(TEXT("properties"), Properties(Widget->Slot));
        Row->SetObjectField(TEXT("slot"), Slot);
        Rows.Add(MakeShared<FJsonValueObject>(Row));
    }
    Result->SetArrayField(TEXT("widgets"), Rows);
    return Result;
}
}

FString UUnrealCodexWidgets::Inspect(const FString& BlueprintPath)
{
    UWidgetBlueprint* Blueprint = CodexWidgets::Load(BlueprintPath);
    return Blueprint ? CodexWidgets::Json(CodexWidgets::Describe(Blueprint)) : CodexWidgets::Error(TEXT("Widget Blueprint not found"));
}

FString UUnrealCodexWidgets::Apply(const FString& BlueprintPath, const FString& OperationsJson)
{
    UWidgetBlueprint* Blueprint = CodexWidgets::Load(BlueprintPath);
    if (!Blueprint || !Blueprint->WidgetTree) return CodexWidgets::Error(TEXT("Widget Blueprint or WidgetTree not found"));
    TArray<TSharedPtr<FJsonValue>> Operations;
    auto Reader = TJsonReaderFactory<>::Create(OperationsJson);
    if (!FJsonSerializer::Deserialize(Reader, Operations) || Operations.Num() < 1 || Operations.Num() > 200)
        return CodexWidgets::Error(TEXT("Expected 1..200 widget operations"));
    // Validate and build on a detached copy. Failure never publishes a partial tree.
    UWidgetTree* Tree = DuplicateObject<UWidgetTree>(Blueprint->WidgetTree, GetTransientPackage(),
        MakeUniqueObjectName(GetTransientPackage(), UWidgetTree::StaticClass()));
    if (!Tree) return CodexWidgets::Error(TEXT("Cannot duplicate WidgetTree"));
    for (const auto& Value : Operations)
    {
        const auto Operation = Value->AsObject();
        if (!Operation) return CodexWidgets::Error(TEXT("Operation must be an object"));
        FString Kind, Name;
        if (!Operation->TryGetStringField(TEXT("operation"), Kind) || !Operation->TryGetStringField(TEXT("name"), Name)
            || Name.IsEmpty() || Name.Len() > 128 || !FName::IsValidXName(Name, INVALID_OBJECTNAME_CHARACTERS))
            return CodexWidgets::Error(TEXT("Operation and valid widget name are required"));
        UWidget* Widget = Tree->FindWidget(FName(*Name));
        if (Kind == TEXT("add"))
        {
            if (Widget || FindObject<UObject>(Tree, *Name)) return CodexWidgets::Error(TEXT("Widget name already exists: ") + Name);
            FString ClassPath;
            if (!Operation->TryGetStringField(TEXT("class"), ClassPath)) return CodexWidgets::Error(TEXT("Widget class is required"));
            UClass* Class = LoadObject<UClass>(nullptr, *ClassPath);
            if (!Class || Class == Blueprint->GeneratedClass || !Class->IsChildOf(UWidget::StaticClass()) || Class->HasAnyClassFlags(CLASS_Abstract | CLASS_Deprecated))
                return CodexWidgets::Error(TEXT("Unsupported widget class: ") + ClassPath);
            Widget = Tree->ConstructWidget<UWidget>(Class, FName(*Name));
        }
        else if (!Widget) return CodexWidgets::Error(TEXT("Widget not found: ") + Name);
        if (Kind == TEXT("remove"))
        {
            if (Widget == Tree->RootWidget) Tree->RootWidget = nullptr;
            else Widget->RemoveFromParent();
            continue;
        }
        if (Kind == TEXT("add") || Kind == TEXT("reparent"))
        {
            FString ParentName;
            Operation->TryGetStringField(TEXT("parent"), ParentName);
            UPanelWidget* Parent = ParentName.IsEmpty() ? nullptr : Cast<UPanelWidget>(Tree->FindWidget(FName(*ParentName)));
            if (!ParentName.IsEmpty() && !Parent) return CodexWidgets::Error(TEXT("Parent must be an existing panel"));
            for (UWidget* Ancestor = Parent; Ancestor; Ancestor = Ancestor->GetParent())
                if (Ancestor == Widget) return CodexWidgets::Error(TEXT("Widget parenting cycle"));
            if (Parent && !Parent->CanHaveMultipleChildren() && Parent->GetChildrenCount() > 0 && Widget->GetParent() != Parent)
                return CodexWidgets::Error(TEXT("Parent accepts only one child"));
            if (!Parent && Tree->RootWidget && Tree->RootWidget != Widget)
                return CodexWidgets::Error(TEXT("Root already exists. Reparent it or remove it first"));
            if (Tree->RootWidget == Widget) Tree->RootWidget = nullptr;
            Widget->RemoveFromParent();
            if (Parent) { if (!Parent->AddChild(Widget)) return CodexWidgets::Error(TEXT("Cannot attach widget")); }
            else Tree->RootWidget = Widget;
        }
        else if (Kind != TEXT("set")) return CodexWidgets::Error(TEXT("Unknown operation: ") + Kind);
        bool IsVariable;
        if (Operation->TryGetBoolField(TEXT("is_variable"), IsVariable)) Widget->bIsVariable = IsVariable;
        for (const auto& Key : {TEXT("properties"), TEXT("slot")})
        {
            if (!Operation->HasField(Key)) continue;
            const TSharedPtr<FJsonObject>* Properties = nullptr;
            if (!Operation->TryGetObjectField(Key, Properties)) return CodexWidgets::Error(TEXT("Properties must be objects"));
            FString Error = CodexWidgets::Set(FString(Key) == TEXT("slot") ? static_cast<UObject*>(Widget->Slot) : Widget, *Properties);
            if (!Error.IsEmpty()) return CodexWidgets::Error(Error);
        }
    }
    const FScopedTransaction Transaction(NSLOCTEXT("UnrealCodex", "Widgets", "Edit widget tree"));
    Blueprint->Modify();
    Blueprint->WidgetTree->Modify();
    UWidgetTree* Published = DuplicateObject<UWidgetTree>(Tree, Blueprint,
        MakeUniqueObjectName(Blueprint, UWidgetTree::StaticClass(), TEXT("WidgetTree")));
    if (!Published) return CodexWidgets::Error(TEXT("Cannot publish widget tree"));
    Published->SetFlags(RF_Transactional);
    Blueprint->WidgetTree = Published;
    FBlueprintEditorUtils::MarkBlueprintAsStructurallyModified(Blueprint);
    return CodexWidgets::Json(CodexWidgets::Describe(Blueprint));
}
