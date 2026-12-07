import AppKit

/// The menu bar, in Russian. Edit items have no target: they go to whatever has the
/// keyboard focus (a text field, the code editor), which is what makes ⌘C and ⌘V work
/// in the page. View and Go items act on the window; Help items on the application.
@MainActor
enum MainMenu {
    static func make(app: AppDelegate, window: MainWindowController) -> NSMenu {
        let bar = NSMenu()

        let services = NSMenu(title: "Службы")
        NSApp.servicesMenu = services
        add(
            "C-lern", to: bar,
            [
                item("О программе C-lern", #selector(NSApplication.orderFrontStandardAboutPanel(_:))),
                .separator(),
                submenu("Службы", services),
                .separator(),
                item("Скрыть C-lern", #selector(NSApplication.hide(_:)), "h"),
                item(
                    "Скрыть остальные", #selector(NSApplication.hideOtherApplications(_:)), "h",
                    [.command, .option]),
                item("Показать все", #selector(NSApplication.unhideAllApplications(_:))),
                .separator(),
                item("Завершить C-lern", #selector(NSApplication.terminate(_:)), "q"),
            ])

        add(
            "Правка", to: bar,
            [
                item("Отменить", Selector(("undo:")), "z"),
                item("Повторить", Selector(("redo:")), "z", [.command, .shift]),
                .separator(),
                item("Вырезать", #selector(NSText.cut(_:)), "x"),
                item("Скопировать", #selector(NSText.copy(_:)), "c"),
                item("Вставить", #selector(NSText.paste(_:)), "v"),
                item(
                    "Вставить и согласовать стиль", #selector(NSTextView.pasteAsPlainText(_:)), "v",
                    [.command, .option, .shift]),
                item("Удалить", #selector(NSText.delete(_:))),
                item("Выбрать все", #selector(NSText.selectAll(_:)), "a"),
            ])

        // ⌘= is ⌘+ without Shift on most keyboards: it zooms in too, without its own line.
        let zoomInAlias = item(
            "Увеличить", #selector(MainWindowController.zoomIn(_:)), "=", target: window)
        zoomInAlias.isHidden = true
        zoomInAlias.allowsKeyEquivalentWhenHidden = true
        add(
            "Вид", to: bar,
            [
                item("Обновить", #selector(MainWindowController.reloadPage(_:)), "r", target: window),
                .separator(),
                item("Увеличить", #selector(MainWindowController.zoomIn(_:)), "+", target: window),
                zoomInAlias,
                item("Уменьшить", #selector(MainWindowController.zoomOut(_:)), "-", target: window),
                item(
                    "Исходный размер", #selector(MainWindowController.resetZoom(_:)), "0",
                    target: window),
                .separator(),
                item(
                    "Полноэкранный режим", #selector(NSWindow.toggleFullScreen(_:)), "f",
                    [.command, .control]),
            ])

        add(
            "Переход", to: bar,
            [
                item("Назад", #selector(MainWindowController.navigateBack(_:)), "[", target: window),
                item(
                    "Вперёд", #selector(MainWindowController.navigateForward(_:)), "]",
                    target: window),
                .separator(),
                item(
                    "На главную", #selector(MainWindowController.goHome(_:)), "h", [.command, .shift],
                    target: window),
            ])

        let windows = add(
            "Окно", to: bar,
            [
                item("Свернуть", #selector(NSWindow.performMiniaturize(_:)), "m"),
                item("Изменить масштаб", #selector(NSWindow.performZoom(_:))),
                item("Закрыть", #selector(NSWindow.performClose(_:)), "w"),
                .separator(),
                item("Все окна — на передний план", #selector(NSApplication.arrangeInFront(_:))),
            ])
        NSApp.windowsMenu = windows

        let help = add(
            "Справка", to: bar,
            [
                item("Открыть журналы", #selector(AppDelegate.openLogs(_:)), target: app),
                item("Состояние песочницы…", #selector(AppDelegate.showSandboxStatus(_:)), target: app),
            ])
        NSApp.helpMenu = help
        return bar
    }

    @discardableResult
    private static func add(_ title: String, to bar: NSMenu, _ items: [NSMenuItem]) -> NSMenu {
        let menu = NSMenu(title: title)
        items.forEach(menu.addItem)
        bar.addItem(submenu(title, menu))
        return menu
    }

    private static func submenu(_ title: String, _ menu: NSMenu) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.submenu = menu
        return item
    }

    private static func item(
        _ title: String, _ action: Selector, _ key: String = "",
        _ modifiers: NSEvent.ModifierFlags = .command, target: AnyObject? = nil
    ) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.keyEquivalentModifierMask = modifiers
        item.target = target
        return item
    }
}
