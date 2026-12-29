import AppIntents

struct FettleRepairReportIntent: AppIntent {
    static let title: LocalizedStringResource = "Check Fettle Mesh Repair"
    static let description = IntentDescription(
        "Read the selected Heal mesh row in Fettle. Check saved geometry validation, vertex and face counts without repairing, slicing or sending a print."
    )
    static let openAppWhenRun = false
    static var authenticationPolicy: IntentAuthenticationPolicy { .requiresLocalDeviceAuthentication }

    func perform() async throws -> some IntentResult & ReturnsValue<String> & ProvidesDialog {
        let answer = SelectedRepair.shared.answer
        return .result(value: answer, dialog: "\(answer)")
    }
}

#if canImport(AppIntents, _version: 301.2)
@available(macOS 27.3, *)
extension FettleRepairReportIntent: ToolIntent {}
#endif
