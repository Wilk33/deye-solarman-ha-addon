# CC2 Notifications 0.1.0

Aplikacja korzysta z lokalnej integracji Elegoo Printer w Home Assistant. Logika powiadomień działa w aplikacji HAOS, bez przepływu Node-RED. Jedna instancja monitoruje jedną drukarkę i może powiadamiać kilka telefonów.

## Instalacja

1. Skopiuj cały katalog `cc2-notifications` do udziału `local_apps` na HAOS (`/local_apps/cc2-notifications` w terminalu, `/addons/cc2-notifications` w starszych instalacjach z poprzednią nazwą katalogu). W sklepie aplikacji odśwież listę i wybierz **CC2 Notifications** w sekcji aplikacji lokalnych.
2. Na stronie urządzenia CC2 sprawdź identyfikatory encji wymienionych poniżej. Jeśli potrzebna encja diagnostyczna jest wyłączona, włącz ją w ustawieniach encji.
3. W Narzędziach deweloperskich HA wypróbuj akcję `notify.mobile_app_...` wybranego telefonu. Wprowadź tę samą nazwę w ustawieniach aplikacji, zapisz i uruchom aplikację.
4. W logach aplikacji sprawdź komunikat „Połączono z Home Assistant i pobrano stany CC2” oraz ewentualną listę brakujących encji.

## Opcje aplikacji

| Pole | Co ustawić |
|---|---|
| `print_status` | Encja **Print Status**, np. ze stanami `printing`, `complete` i `idle` |
| `task_id` | Encja **Task ID**. Wstępnie ustawiono `sensor.drukarka_3d_cc2_task_id` zgodnie z wytycznymi. |
| `file_name` | Encja **File Name**. Warto ustawić razem z Task ID, zwłaszcza gdy integracja zastępuje UUID identyfikatorem wyliczanym z nazwy pliku. Wymagana, gdy nie ustawiono Task ID. |
| `bed_temperature` | Encja aktualnej temperatury stołu w °C |
| `target_bed_temperature` | Encja zadanej temperatury stołu w °C. Aplikacja oczekuje liczbowego zera przy wyłączonej grzałce. |
| `print_error_reason` | Encja **Print Error Reason**, preferowane źródło przyczyny |
| `print_error` | Encja **Print Error**, dodatkowe źródło kodu. Warto włączyć obie encje błędów. |
| `notification_targets` | Lista pełnych akcji `notify.mobile_app_...`. Wymagany co najmniej jeden cel. |
| `telemetry_entities` | Opcjonalna lista dodatkowych encji zmieniających się podczas druku, np. Percent Complete, Current Layer i aktualna temperatura dyszy |
| `cooling_threshold_c` | Domyślnie 30°C. Dopasuj próg do używanego materiału i powierzchni. |
| `stale_after_seconds` | Domyślnie 120 s bez zmiany ważnej wartości podczas druku lub oczekiwania na odbiór |
| `offline_alert_after_seconds` | Domyślnie 300 s od stwierdzenia przerwy w telemetrii. `0` wyłącza powiadomienia o przerwie i powrocie. |

Identyfikatory zależą od instalacji. W **Narzędzia deweloperskie > Szablon** można odczytać identyfikatory i wartości encji po unikalnym fragmencie identyfikatora urządzenia.

```jinja
{% for e in states if 'drukarka_3d_cc2' in e.entity_id -%}
{{ e.entity_id }} = {{ e.state }}
{% endfor %}
```

## Zachowanie przy przerwie w komunikacji

- **HAOS lub WebSocket** - ping aplikacyjny wykrywa także otwarte połączenie bez odpowiedzi. Każde ponowne połączenie odtwarza subskrypcję i pobiera pełny zestaw bieżących stanów encji.
- **Drukarka lub integracja Elegoo** - niedostępny Print Status albo brak zmian obserwowanych wartości podczas druku lub chłodzenia wstrzymuje ocenę. Po powrocie telemetrii aplikacja porównuje aktualny status z zapisanym zadaniem. Jeśli po całej przerwie widać tylko `idle`, wynik wydruku pozostaje niepotwierdzony.
- **Ostygnięcie** - wymaga zakończenia śledzonego zadania, wiarygodnego pomiaru temperatury stołu, wyłączonej grzałki i braku kolejnego druku. Po wykrytej przerwie w trakcie monitorowania wymagany jest pomiar stołu ze znacznikiem zmiany od początku przerwy. Aplikacja odracza powiadomienie, gdy HAOS wciąż pokazuje poprzednią wartość. Potwierdzone rozpoczęcie następnego zadania usuwa oczekujące powiadomienie o odbiorze poprzedniego.
- **Błędy** - ogólny sygnał czeka krótko na szczegółową przyczynę. Zmiana przyczyny jest zgłaszana, a powrót tego samego błędu po jego ustąpieniu tworzy nowe powiadomienie. Nieznana wartość udostępniona jako kod trafia do treści. Jeżeli integracja zastąpi surowy kod wartością `unrecognized`, aplikacja dysponuje tylko tą wartością.
- **Restart i wysyłka** - stan zadania oraz powiadomienia oczekujące na wysłanie są w bazie SQLite w `/data`. Czas oczekiwania na ponowienie rośnie do 5 min. Powtórzenie używa tego samego tagu Companion. Odpowiedź HTTP potwierdza przyjęcie akcji przez HA, a w razie utraty odpowiedzi telefon może dostać ponowny sygnał. Tag pozwala Companion zastąpić poprzedni wpis.

Zawieszenie wykrywane po braku zmian telemetrii jest oceną na podstawie encji. Bardzo stabilne temperatury lub długie wstrzymanie mogą wydłużyć oczekiwanie na świeży stan albo uruchomić alert. Integracja Elegoo obsługuje własne połączenie z CC2, a aplikacja może zweryfikować tylko dane, które integracja udostępnia Home Assistant. Powiadomienia o przerwie dotyczą drukowania i oczekiwania na odbiór. Wyłączenie bezczynnej drukarki może pojawić się w logu.

## Próba odbiorcza na HAOS

Sprawdź na małym wydruku trzy powiadomienia. Dla próby komunikacji najpierw potwierdź, że dodatek widzi aktywne zadanie. Zasymuluj kilkuminutową utratę dostępu HAOS do telemetrii drukarki w trakcie druku lub chłodzenia. Zweryfikuj, że w tym czasie nie przychodzi komunikat o odbiorze i że po powrocie aktualnego pomiaru aplikacja kontynuuje właściwe zadanie. Zrestartuj aplikację podczas chłodzenia i potwierdź, że powiadomienie o zakończeniu się nie powtarza.

## Źródła

- [Elegoo Printer v2.17.0 - mapowanie stanów CC2 i identyfikator zadania](https://github.com/danielcherubini/elegoo-homeassistant/blob/v2.17.0/custom_components/elegoo_printer/cc2/models.py)
- [Elegoo Printer v2.17.0 - dostępność encji i ponowne połączenie](https://github.com/danielcherubini/elegoo-homeassistant/blob/v2.17.0/custom_components/elegoo_printer/coordinator.py)
- [Home Assistant - komunikacja aplikacji przez Supervisor](https://developers.home-assistant.io/docs/apps/communication/)
- [Home Assistant - instalacja lokalnej aplikacji](https://contributors.home-assistant.io/apps/first-app/)
- [Home Assistant - WebSocket API](https://developers.home-assistant.io/docs/api/websocket/)
- [Home Assistant Companion - powiadomienia i tagi](https://companion.home-assistant.io/docs/notifications/notifications-basic/#replacing)
