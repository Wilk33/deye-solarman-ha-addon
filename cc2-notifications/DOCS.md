# CC2 Notifications 0.4.0

Aplikacja korzysta z lokalnej integracji Elegoo Printer w Home Assistant. Logika powiadomień działa w aplikacji HAOS, bez przepływu Node-RED. Jedna instancja monitoruje jedną drukarkę i może powiadamiać kilka telefonów.

## Powiadomienia

| Zdarzenie | Dzwonek Home Assistant | Telefon |
|---|---|---|
| Zakończenie druku | Powiadomienie o przejściu do chłodzenia | |
| Wydruk gotowy do odbioru | Powiadomienie | Powiadomienie Companion |
| Awaria podczas druku | Powiadomienie z tytułem **ALARM** | Powiadomienie Companion |
| Ostrzeżenie drukarki, np. kończący się filament | Powiadomienie | |
| Utrata telemetrii w stanie `printing` | Powiadomienie z tytułem **ALARM** po ustawionym czasie | |
| Powrót telemetrii po alarmie | Powiadomienie | |

Wpisy trafiają do dzwonka przez `persistent_notification.create`. Home Assistant udostępnia tytuł, treść i identyfikator wpisu. Słowo **ALARM** w tytule wyróżnia awarię lub dłuższą przerwę. Aplikacja przenosi oczekujące wpisy z 0.1.0 do właściwych kanałów przy pierwszym uruchomieniu po aktualizacji.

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
| `notification_targets` | Opcjonalna lista pełnych akcji `notify.mobile_app_...` do powiadomień o odbiorze i awarii druku |
| `percent_complete`, `current_layer`, `total_layers` | Encje postępu i warstw. Puste pola używają standardowych sufiksów Elegoo Printer przy prefiksie z Task ID, nazwy pliku lub temperatury stołu. Ustaw ręcznie, jeśli encje zostały przemianowane. |
| `telemetry_entities` | Opcjonalna lista dodatkowych encji zmieniających się podczas druku, np. Percent Complete, Current Layer i aktualna temperatura dyszy |
| `cooling_threshold_c` | Domyślnie 30°C. Dopasuj próg do używanego materiału i powierzchni. |
| `post_print_cooling` | Włącza sterowanie wentylatorami po wydruku. Domyślnie wyłączone. |
| `cooling_fans` | Encje wentylatorów. Domyślnie wentylator pomocniczy i wentylator komory CC2. |
| `cooling_fan_speed_percent` | Domyślna prędkość wentylatorów od 0 do 100%. Dotychczasowe ustawienia zachowują 100%. |
| `cooling_fan_overrides` | Opcjonalne prędkości poszczególnych encji z `cooling_fans`. Każdy wpis zawiera `entity_id` oraz `percentage` od 0 do 100. |
| `stale_after_seconds` | Domyślnie 120 s bez zmiany ważnej wartości podczas druku lub oczekiwania na odbiór |
| `offline_alert_after_seconds` | Domyślnie 300 s od stwierdzenia przerwy w telemetrii. Alarm wymaga utraty telemetrii w stanie Status Druku = `printing`. `0` wyłącza wpisy w dzwonku o przerwie i powrocie. |

Identyfikatory zależą od instalacji. W **Narzędzia deweloperskie > Szablon** można odczytać identyfikatory i wartości encji po unikalnym fragmencie identyfikatora urządzenia.

```jinja
{% for e in states if 'drukarka_3d_cc2' in e.entity_id -%}
{{ e.entity_id }} = {{ e.state }}
{% endfor %}
```

## Rozpoznawanie końca druku

Aplikacja przyjmuje `complete` dla śledzonego zadania. Obsługuje też bezpośrednie przejście do `idle`. W tym przypadku zapamiętuje podczas `printing` zgodne dane o końcowych warstwach i postępie: ostatnią warstwę przy co najmniej 99% albo przedostatnią warstwę przy 100%. Po przejściu do `idle` czeka 4 s na dodatkowe stany i wymaga wyłączonej grzałki stołu. Anulowanie, aktywna awaria, utrata wiarygodnej telemetrii lub wskazanie innego zadania przerywają tę ścieżkę.

Czas końca wyświetlany przez Elegoo Printer jest szacunkiem z pozostałego czasu drukowania. Jeśli dostępne dane kończą się na samym `idle`, wynik wydruku pozostaje niepotwierdzony.

## Chłodzenie wentylatorami

Po włączeniu `post_print_cooling` aplikacja ustawia wentylatory z listy `cooling_fans` na skonfigurowane prędkości. Robi to po rozpoznaniu zakończenia druku, gdy CC2 zgłasza `idle`, zadana temperatura stołu wynosi 0°C, a aktualna przekracza `cooling_threshold_c`. Przy temperaturze równej lub niższej od progu wysyła polecenie wyłączenia. Ten sam próg służy powiadomieniu o odbiorze.

Domyślne encje to `fan.drukarka_3d_cc2_auxiliary_fan` i `fan.drukarka_3d_cc2_enclosure_fan`. Przy niedostępnych lub nieaktualnych danych aplikacja wstrzymuje wysyłanie poleceń. Zapamiętuje obsługiwane wentylatory, więc po powrocie telemetrii lub restarcie może dokończyć chłodzenie i je wyłączyć. Po wykryciu kolejnego zadania sterowanie wraca do drukarki.

`cooling_fan_speed_percent` dotyczy wszystkich wentylatorów z `cooling_fans`. Wpis w `cooling_fan_overrides` ma pierwszeństwo dla wybranej encji. Wartość 0 pomija dany wentylator podczas chłodzenia. Przykład ustawia 60% dla wentylatora pomocniczego i 40% dla wentylatora komory.

```yaml
cooling_fan_speed_percent: 60
cooling_fan_overrides:
  - entity_id: fan.drukarka_3d_cc2_enclosure_fan
    percentage: 40
```

## Zachowanie przy przerwie w komunikacji

- **HAOS lub WebSocket** - ping aplikacyjny wykrywa także otwarte połączenie bez odpowiedzi. Każde ponowne połączenie odtwarza subskrypcję i pobiera pełny zestaw bieżących stanów encji.
- **Drukarka lub integracja Elegoo** - niedostępny Print Status albo brak zmian obserwowanych wartości podczas druku lub chłodzenia wstrzymuje ocenę. Po powrocie telemetrii aplikacja porównuje aktualny status z zapisanym zadaniem. Jeśli po całej przerwie widać tylko `idle`, wynik wydruku pozostaje niepotwierdzony.
- **Ostygnięcie** - wymaga zakończenia śledzonego zadania, wiarygodnego pomiaru temperatury stołu, wyłączonej grzałki i braku kolejnego druku. Po wykrytej przerwie w trakcie monitorowania wymagany jest pomiar stołu ze znacznikiem zmiany od początku przerwy. Aplikacja odracza powiadomienie, gdy HAOS wciąż pokazuje poprzednią wartość. Potwierdzone rozpoczęcie następnego zadania usuwa oczekujące powiadomienie o odbiorze poprzedniego.
- **Błędy** - ogólny sygnał czeka krótko na szczegółową przyczynę. Zmiana przyczyny jest zgłaszana, a powrót tego samego błędu po jego ustąpieniu tworzy nowe powiadomienie. Nieznana wartość udostępniona jako kod trafia do treści. Jeżeli integracja zastąpi surowy kod wartością `unrecognized`, aplikacja dysponuje tylko tą wartością.
- **Restart i wysyłka** - stan zadania oraz powiadomienia oczekujące na wysłanie są w bazie SQLite w `/data`. Czas oczekiwania na ponowienie rośnie do 5 min. Powtórzenie używa tego samego identyfikatora wpisu w HA albo tagu Companion. Odpowiedź HTTP potwierdza przyjęcie akcji przez HA, a w razie utraty odpowiedzi telefon może dostać ponowny sygnał. Tag pozwala Companion zastąpić poprzedni wpis.

Zawieszenie wykrywane po braku zmian telemetrii jest oceną na podstawie encji. Do alarmu liczy się ostatnia dostępna wartość skonfigurowanej encji **Status Druku** przed rozpoczęciem przerwy. Tylko `printing` może wywołać alarm o przerwie w dzwonku. Wyłączenie drukarki w trakcie chłodzenia, w bezczynności, podczas przygotowania lub pauzy pozostaje zdarzeniem w dzienniku. Bez świeżej telemetrii aplikacja wstrzymuje ocenę ostygnięcia i sterowanie wentylatorami. O powrocie informuje po przerwie, dla której wystawiła alarm.

## Próba odbiorcza na HAOS

Na małym wydruku sprawdź wpis o zakończeniu w dzwonku i powiadomienie na telefon po ostygnięciu stołu. Zasymuluj kilkuminutową utratę telemetrii podczas druku lub chłodzenia i sprawdź, czy aplikacja wznawia monitorowanie po powrocie aktualnego pomiaru. Zrestartuj aplikację podczas chłodzenia i potwierdź, że wpis o zakończeniu się nie powtarza.

## Źródła

- [Elegoo Printer v2.17.0 - mapowanie stanów CC2 i identyfikator zadania](https://github.com/danielcherubini/elegoo-homeassistant/blob/v2.17.0/custom_components/elegoo_printer/cc2/models.py)
- [Elegoo Printer v2.17.0 - dostępność encji i ponowne połączenie](https://github.com/danielcherubini/elegoo-homeassistant/blob/v2.17.0/custom_components/elegoo_printer/coordinator.py)
- [Elegoo Printer v2.17.0 - szacowanie czasu zakończenia](https://github.com/danielcherubini/elegoo-homeassistant/blob/v2.17.0/custom_components/elegoo_printer/sdcp/models/printer.py#L588)
- [Home Assistant - powiadomienia trwałe w dzwonku](https://www.home-assistant.io/integrations/persistent_notification/)
- [Home Assistant - akcje wentylatorów](https://www.home-assistant.io/integrations/fan/)
- [Home Assistant - komunikacja aplikacji przez Supervisor](https://developers.home-assistant.io/docs/apps/communication/)
- [Home Assistant - instalacja lokalnej aplikacji](https://contributors.home-assistant.io/apps/first-app/)
- [Home Assistant - WebSocket API](https://developers.home-assistant.io/docs/api/websocket/)
- [Home Assistant Companion - powiadomienia i tagi](https://companion.home-assistant.io/docs/notifications/notifications-basic/#replacing)
