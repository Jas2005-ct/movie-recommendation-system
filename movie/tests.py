import json
from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .management.commands.sync_watchmode import (
    Command as WatchmodeCommand,
    movie_defaults_from_watchmode,
    parse_watchmode_date,
    resolve_language_codes,
)
from .models import EmotionLog, Genre, Movie, MovieGenre, Person, Review, WatchHistory
from .services import watchmode


class ReviewApiTests(TestCase):
    def setUp(self):
        self.movie = Movie.objects.create(
            tmdb_id=1001,
            title='Test Movie',
            content_type='movie',
            language='hi',
        )
        self.url = reverse('add_review')

    def _post(self, payload):
        return self.client.post(
            self.url,
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_valid_review_is_saved_with_sentiment(self):
        response = self._post({
            'tmdb_id': self.movie.tmdb_id,
            'rating': 5,
            'review_text': 'This was a wonderful and delightful film.',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        review = Review.objects.get()
        self.assertEqual(review.rating, 5)
        self.assertIsNotNone(review.sentiment_score)

    def test_out_of_range_rating_is_rejected(self):
        for rating in (0, 6, -1, 99):
            response = self._post({
                'tmdb_id': self.movie.tmdb_id,
                'rating': rating,
                'review_text': 'Test',
            })
            self.assertEqual(response.status_code, 400)
        self.assertEqual(Review.objects.count(), 0)

    def test_non_integer_rating_is_rejected(self):
        response = self._post({
            'tmdb_id': self.movie.tmdb_id,
            'rating': 'not-a-number',
            'review_text': 'Test',
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Review.objects.count(), 0)

    def test_review_text_must_be_a_string(self):
        response = self._post({
            'tmdb_id': self.movie.tmdb_id,
            'rating': 5,
            'review_text': 12345,
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Review.objects.count(), 0)

    def test_unknown_movie_returns_404(self):
        response = self._post({
            'tmdb_id': 999999,
            'rating': 5,
            'review_text': 'Test',
        })
        self.assertEqual(response.status_code, 404)


class SearchTests(TestCase):
    def setUp(self):
        Movie.objects.create(
            tmdb_id=2001, title='The Great Adventure',
            overview='An epic journey', poster_path='/poster.jpg',
        )

    def test_malformed_search_query_does_not_error(self):
        # The TS query parser rejects unmatched quotes, but the view must not 500.
        response = self.client.get(reverse('search_results'), {'query': '"unbalanced'})
        self.assertEqual(response.status_code, 200)

    def test_normal_search_returns_matches(self):
        response = self.client.get(reverse('search_results'), {'query': 'Adventure'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'The Great Adventure')

    def test_postgres_parser_error_falls_back_to_icontains(self):
        # Simulate the PostgreSQL path and a query the TS parser rejects.
        with patch('movie.views.connection') as mock_connection:
            mock_connection.vendor = 'postgresql'
            with patch('movie.views.SearchQuery', side_effect=ValidationError('bad')):
                response = self.client.get(
                    reverse('search_results'), {'query': 'Adventure'}
                )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'The Great Adventure')


class CategoryLanguageTests(TestCase):
    """Home rows and category pages must agree on their language groups.

    Regression: the South Indian category page hard-coded ['ta','ml','kn']
    and silently dropped Telugu while the home row included it — the
    category's own description even promised "Tamil, Telugu, Malayalam &
    Kannada".
    """

    def _movie(self, tmdb_id, title, language):
        return Movie.objects.create(
            tmdb_id=tmdb_id, title=title, language=language,
            content_type='movie', poster_path='/poster.jpg',
        )

    def test_south_indian_category_includes_telugu(self):
        self._movie(4001, 'Tamil Hit', 'ta')
        self._movie(4002, 'Telugu Hit', 'te')
        self._movie(4006, 'Malayalam Hit', 'ml')
        self._movie(4007, 'Kannada Hit', 'kn')
        self._movie(4003, 'Hindi Hit', 'hi')

        response = self.client.get(
            reverse('movie_list_category', args=['south_indian'])
        )
        self.assertEqual(response.status_code, 200)
        titles = [m['name'] for m in response.context['movies']]
        self.assertIn('Tamil Hit', titles)
        self.assertIn('Telugu Hit', titles)
        self.assertIn('Malayalam Hit', titles)
        self.assertIn('Kannada Hit', titles)
        self.assertNotIn('Hindi Hit', titles)

    def test_bollywood_category_stays_hindi_only(self):
        self._movie(4004, 'Hindi Hit', 'hi')
        self._movie(4005, 'Telugu Miss', 'te')

        response = self.client.get(
            reverse('movie_list_category', args=['bollywood'])
        )
        titles = [m['name'] for m in response.context['movies']]
        self.assertIn('Hindi Hit', titles)
        self.assertNotIn('Telugu Miss', titles)

    def test_home_and_category_page_show_the_same_telugu_movie(self):
        # Both views read the same shared constants now; this pins the
        # behaviour that used to diverge between them.
        self._movie(4006, 'Telugu Everywhere', 'te')

        home = self.client.get(reverse('index'))
        category = self.client.get(
            reverse('movie_list_category', args=['south_indian'])
        )
        home_titles = [m['name'] for m in home.context['south_indian']]
        category_titles = [m['name'] for m in category.context['movies']]
        self.assertIn('Telugu Everywhere', home_titles)
        self.assertIn('Telugu Everywhere', category_titles)


class TvShowsHiddenTests(TestCase):
    """The whole TV surface is hidden while TV_SHOWS_ENABLED is off (default)."""

    def setUp(self):
        self.show = Movie.objects.create(
            tmdb_id=5001, title='Secret Serial', content_type='tv',
            poster_path='/tv.jpg', language='hi', overview='A hidden show.',
        )
        self.movie = Movie.objects.create(
            tmdb_id=5002, title='Secret Agent Movie', content_type='movie',
            poster_path='/poster.jpg', language='hi', overview='A movie.',
        )

    def test_tv_endpoints_404(self):
        self.assertEqual(self.client.get(reverse('show')).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse('show_details', args=[self.show.tmdb_id])
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse('movie_list_category', args=['tv_shows'])
            ).status_code,
            404,
        )

    def test_movie_detail_404_for_tv_rows(self):
        # /movie/<tv-id>/ must not be a back door into the hidden surface.
        tv_url = reverse('movie_detail', args=[self.show.tmdb_id])
        self.assertEqual(self.client.get(tv_url).status_code, 404)
        movie_url = reverse('movie_detail', args=[self.movie.tmdb_id])
        self.assertEqual(self.client.get(movie_url).status_code, 200)

    def test_category_page_has_no_tv_card(self):
        response = self.client.get(reverse('sort'))
        ids = [c['category_id'] for c in response.context['ca']]
        self.assertNotIn('tv_shows', ids)

    def test_header_has_no_tv_nav_link(self):
        # Every page extends header.html, so any page proves the gate.
        response = self.client.get(reverse('index'))
        self.assertNotContains(response, reverse('show'))

    def test_search_excludes_tv_titles(self):
        response = self.client.get(reverse('search_results'), {'query': 'Secret'})
        self.assertContains(response, 'Secret Agent Movie')
        self.assertNotContains(response, 'Secret Serial')

    def test_autocomplete_excludes_tv_titles(self):
        response = self.client.get(
            reverse('search_suggestions'), {'query': 'Secret'}
        )
        titles = [r['title'] for r in response.json()['results']]
        self.assertIn('Secret Agent Movie', titles)
        self.assertNotIn('Secret Serial', titles)

    def test_review_api_rejects_tv_rows(self):
        # The write APIs must be gated too, or hidden TV rows could still
        # collect reviews through POST /api/reviews/.
        response = self.client.post(
            reverse('add_review'),
            data=json.dumps({
                'tmdb_id': self.show.tmdb_id, 'rating': 5,
                'review_text': 'Sneaky review.',
            }),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(Review.objects.count(), 0)
        # Movie rows still accept reviews.
        ok = self.client.post(
            reverse('add_review'),
            data=json.dumps({
                'tmdb_id': self.movie.tmdb_id, 'rating': 5,
                'review_text': 'Fine review.',
            }),
            content_type='application/json',
        )
        self.assertEqual(ok.status_code, 200)

    def test_watch_history_api_rejects_tv_rows(self):
        from django.contrib.auth.models import User
        user = User.objects.create_user(username='tvviewer', password='pass12345')
        self.client.force_login(user)
        response = self.client.post(
            reverse('add_watch_history'),
            data=json.dumps({'tmdb_id': self.show.tmdb_id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(WatchHistory.objects.count(), 0)

    def test_genre_with_only_tv_titles_is_hidden(self):
        tv_genre = Genre.objects.create(tmdb_id=901, name='Zzz TV Only')
        movie_genre = Genre.objects.create(tmdb_id=902, name='Aaa Real')
        MovieGenre.objects.create(movie=self.show, genre=tv_genre)
        MovieGenre.objects.create(movie=self.movie, genre=movie_genre)

        response = self.client.get(reverse('genre'))
        names = [g['genre'] for g in response.context['cat']]
        self.assertIn('Aaa Real', names)
        self.assertNotIn('Zzz TV Only', names)


@override_settings(TV_SHOWS_ENABLED=True)
class TvShowsEnabledTests(TestCase):
    """Re-enabling TV_SHOWS_ENABLED restores the entire surface."""

    def setUp(self):
        self.show = Movie.objects.create(
            tmdb_id=5101, title='Visible Serial', content_type='tv',
            poster_path='/tv.jpg', language='hi', overview='A show.',
        )
        self.movie = Movie.objects.create(
            tmdb_id=5102, title='Visible Movie', content_type='movie',
            poster_path='/poster.jpg', language='hi', overview='A movie.',
        )

    def test_tv_listing_and_detail_render(self):
        response = self.client.get(reverse('show'))
        self.assertEqual(response.status_code, 200)
        titles = [m['name'] for m in response.context['sh']]
        self.assertIn('Visible Serial', titles)

        detail = self.client.get(
            reverse('show_details', args=[self.show.tmdb_id])
        )
        self.assertEqual(detail.status_code, 200)

    def test_tv_category_lists_only_tv_titles(self):
        response = self.client.get(
            reverse('movie_list_category', args=['tv_shows'])
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['title'], 'TV Shows')
        titles = [m['name'] for m in response.context['movies']]
        self.assertIn('Visible Serial', titles)
        self.assertNotIn('Visible Movie', titles)

    def test_nav_link_and_category_card_return(self):
        home = self.client.get(reverse('index'))
        self.assertContains(home, reverse('show'))

        category = self.client.get(reverse('sort'))
        ids = [c['category_id'] for c in category.context['ca']]
        self.assertIn('tv_shows', ids)

    def test_search_includes_tv_titles_again(self):
        response = self.client.get(reverse('search_results'), {'query': 'Visible'})
        self.assertContains(response, 'Visible Serial')

    def test_autocomplete_includes_tv_titles_again(self):
        response = self.client.get(
            reverse('search_suggestions'), {'query': 'Visible'}
        )
        titles = [r['title'] for r in response.json()['results']]
        self.assertIn('Visible Serial', titles)

    def test_tv_detail_rejects_movie_ids(self):
        # /tv-shows/<movie-id>/ must 404: movies live on /movie/<id>/.
        response = self.client.get(
            reverse('show_details', args=[self.movie.tmdb_id])
        )
        self.assertEqual(response.status_code, 404)


class DetailViewTests(TestCase):
    def test_year_is_none_when_release_date_missing(self):
        movie = Movie.objects.create(tmdb_id=3001, title='Undated')
        self.assertIsNone(movie.year)

    @override_settings(TV_SHOWS_ENABLED=True)
    def test_tv_detail_uses_tmdb_genre_id(self):
        genre = Genre.objects.create(tmdb_id=987, name='Drama')
        show = Movie.objects.create(
            tmdb_id=3002, title='Test Show', content_type='tv', language='hi'
        )
        MovieGenre.objects.create(movie=show, genre=genre)
        response = self.client.get(reverse('show_details', args=[show.tmdb_id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['genres'][0]['id'], genre.tmdb_id)
        self.assertNotEqual(response.context['genres'][0]['id'], genre.id)


class InteractionApiTests(TestCase):
    def test_watch_history_is_recorded_for_logged_in_user(self):
        from django.contrib.auth.models import User

        user = User.objects.create_user(username='viewer', password='pass12345')
        self.client.force_login(user)
        movie = Movie.objects.create(tmdb_id=4001, title='Watched Movie')
        response = self.client.post(
            reverse('add_watch_history'),
            data=json.dumps({'tmdb_id': movie.tmdb_id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(WatchHistory.objects.count(), 1)

    def test_anonymous_watch_history_is_skipped(self):
        movie = Movie.objects.create(tmdb_id=4002, title='Anon Watched')
        response = self.client.post(
            reverse('add_watch_history'),
            data=json.dumps({'tmdb_id': movie.tmdb_id}),
            content_type='application/json',
        )
        self.assertEqual(response.json()['status'], 'skipped')
        self.assertEqual(WatchHistory.objects.count(), 0)

    def test_emotion_log_rejects_invalid_emotion(self):
        response = self.client.post(
            reverse('add_emotion_log'),
            data=json.dumps({'emotion': 'not-an-emotion'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(EmotionLog.objects.count(), 0)

    def test_emotion_log_accepts_valid_emotion(self):
        response = self.client.post(
            reverse('add_emotion_log'),
            data=json.dumps({'emotion': 'Happy'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(EmotionLog.objects.get().emotion, 'happy')


class WatchmodeSyncTests(TestCase):
    def test_mapping_watchmode_to_movie_defaults(self):
        defaults = movie_defaults_from_watchmode(
            {'id': 1, 'title': 'Fallback', 'tmdb_id': 123, 'type': 'movie'},
            {
                'title': 'Real Title',
                'type': 'movie',
                'original_language': 'ta',
                'release_date': '2024-05-01',
                'posterLarge': 'https://img.example/poster.jpg',
                'user_rating': 8.4,
                'popularity_percentile': 97.5,
                'plot_overview': 'A Tamil film.',
            },
        )
        self.assertEqual(defaults['title'], 'Real Title')
        self.assertEqual(defaults['content_type'], 'movie')
        self.assertEqual(defaults['language'], 'ta')
        self.assertEqual(defaults['vote_average'], 8.4)
        self.assertEqual(defaults['poster_path'], 'https://img.example/poster.jpg')

    def test_absolute_poster_url_is_passed_through(self):
        movie = Movie.objects.create(
            tmdb_id=7001, title='Poster Test',
            poster_path='https://img.example/p.jpg',
            backdrop_path='https://img.example/b.jpg',
        )
        self.assertEqual(movie.poster_url, 'https://img.example/p.jpg')
        self.assertEqual(movie.backdrop_url, 'https://img.example/b.jpg')

    def test_sync_command_upserts_movie_and_genre(self):
        details = {
            'title': 'Hindi Hit',
            'type': 'movie',
            'original_language': 'hi',
            'release_date': '2024-05-01',
            'posterLarge': 'https://img.example/p.jpg',
            'user_rating': 8.0,
            'popularity_percentile': 95.0,
            'genres': [4],
            'plot_overview': 'A story.',
        }
        with patch.object(watchmode, 'status', return_value={'quota': 2500, 'quotaUsed': 0}), \
             patch.object(watchmode, 'genres', return_value=[
                 {'id': 4, 'name': 'Comedy', 'tmdb_id': 35}
             ]), \
             patch.object(watchmode, 'list_titles', return_value={
                 'titles': [{'id': 1, 'tmdb_id': 123, 'title': 'Hindi Hit', 'type': 'movie'}],
                 'total_pages': 1,
             }), \
             patch.object(watchmode, 'title_details', return_value=details), \
             patch.object(watchmode, 'title_cast_crew', return_value=[]):
            call_command('sync_watchmode', pages=1)

        movie = Movie.objects.get(tmdb_id=123)
        self.assertEqual(movie.title, 'Hindi Hit')
        self.assertEqual(movie.language, 'hi')
        self.assertEqual(movie.poster_url, 'https://img.example/p.jpg')
        self.assertTrue(movie.genres.filter(name='Comedy').exists())

    def test_parse_watchmode_date(self):
        self.assertEqual(parse_watchmode_date('1963-12-18'), '1963-12-18')
        self.assertEqual(parse_watchmode_date('1963'), '1963-01-01')
        self.assertEqual(parse_watchmode_date('February 2, 1963'), '1963-02-02')
        self.assertIsNone(parse_watchmode_date('February 2'))
        self.assertIsNone(parse_watchmode_date('not a date'))
        self.assertIsNone(parse_watchmode_date('0000'))
        self.assertIsNone(parse_watchmode_date('1500-01-01'))

    def test_language_resolution_defaults_to_tamil(self):
        self.assertEqual(resolve_language_codes({}), 'ta')
        self.assertEqual(
            resolve_language_codes({'language_codes': ['ta', 'en']}), 'en,ta'
        )
        self.assertEqual(
            resolve_language_codes({
                'language_codes': ['ta'],
                'all_languages': True,
            }),
            'en,hi,kn,ml,ta,te',
        )
        self.assertEqual(resolve_language_codes({'languages': 'te,hi'}), 'hi,te')

    def test_command_defaults_to_tamil_titles(self):
        details = {'title': 'Tamil Film', 'type': 'movie', 'original_language': 'ta'}
        with patch.object(watchmode, 'status', return_value={'quota': 2500, 'quotaUsed': 0}), \
             patch.object(watchmode, 'genres', return_value=[]), \
             patch.object(watchmode, 'list_titles', return_value={
                 'titles': [{'id': 9, 'tmdb_id': 999, 'title': 'Tamil Film'}],
                 'total_pages': 1,
             }) as list_titles, \
             patch.object(watchmode, 'title_details', return_value=details), \
             patch.object(watchmode, 'title_cast_crew', return_value=[]):
            call_command('sync_watchmode', pages=1, limit=1)
        self.assertEqual(list_titles.call_args.kwargs['languages'], 'ta')

    def test_partial_person_date_does_not_crash(self):
        command = WatchmodeCommand()
        person = command._person(
            {'person_id': 1, 'full_name': 'Test Person'},
            info={'full_name': 'Test Person', 'date_of_birth': 'February 2'},
        )
        self.assertIsNone(person.birthday)

    def test_person_lookup_tolerates_duplicate_names(self):
        # Person.name is not unique (homonyms; TMDB-created rows), and the
        # name fallback used to crash the whole sync with
        # MultipleObjectsReturned on the second same-named row.
        Person.objects.create(name='Test Person')
        duplicate = Person.objects.create(name='Test Person', popularity=5.0)
        command = WatchmodeCommand()

        person = command._person(
            {'person_id': 1, 'full_name': 'Test Person'}, info={},
        )
        self.assertEqual(person.pk, duplicate.pk)  # most popular row wins
        self.assertEqual(Person.objects.filter(name='Test Person').count(), 2)

        # Equal popularity → lowest id wins (deterministic tie-break).
        Person.objects.update(popularity=0.0)
        tie = command._person(
            {'person_id': 1, 'full_name': 'Test Person'}, info={},
        )
        self.assertEqual(
            tie.pk, Person.objects.filter(name='Test Person')
            .order_by('id').first().pk,
        )

        # Reusing a row fills its blanks from later credits, but never
        # clobbers what is already stored.
        tie.gender = 1
        tie.save()
        command._person(
            {'person_id': 1, 'full_name': 'Test Person'},
            info={'full_name': 'Test Person', 'gender': 'm',
                  'biography': 'A short life.'},
        )
        tie.refresh_from_db()
        self.assertEqual(tie.gender, 1)              # untouched
        self.assertEqual(tie.biography, 'A short life.')  # blank filled

        # No match at all → exactly one new row is created.
        created = command._person(
            {'person_id': 2, 'full_name': 'Fresh Person'}, info={},
        )
        self.assertEqual(
            Person.objects.filter(name='Fresh Person').count(), 1,
        )
        self.assertEqual(created.name, 'Fresh Person')

    @override_settings(WATCHMODE_API_KEY='test-key')
    def test_404_is_not_retried(self):
        response = Mock(status_code=404, headers={})
        with patch.object(watchmode.requests, 'get', return_value=response) as get:
            with self.assertRaises(watchmode.WatchmodeError):
                watchmode.title_details(123)
        self.assertEqual(get.call_count, 1)

    @override_settings(WATCHMODE_API_KEY='test-key')
    def test_429_is_retried(self):
        limited = Mock(status_code=429, headers={})
        ok = Mock(status_code=200, headers={})
        ok.json.return_value = {'ok': True}
        with patch.object(watchmode.time, 'sleep'), \
             patch.object(watchmode.requests, 'get',
                          side_effect=[limited, ok]) as get:
            data = watchmode.title_details(123)
        self.assertEqual(data, {'ok': True})
        self.assertEqual(get.call_count, 2)

    @override_settings(WATCHMODE_API_KEY='test-key')
    def test_malformed_json_raises_watchmode_error(self):
        response = Mock(status_code=200, headers={})
        response.json.side_effect = ValueError('not json')
        with patch.object(watchmode.time, 'sleep'), \
             patch.object(watchmode.requests, 'get', return_value=response):
            with self.assertRaises(watchmode.WatchmodeError):
                watchmode.title_details(123)

    @override_settings(WATCHMODE_API_KEY='')
    def test_missing_api_key_fails_without_network(self):
        with patch.object(watchmode.requests, 'get') as get:
            with self.assertRaises(watchmode.WatchmodeError):
                watchmode.status()
        get.assert_not_called()

    def test_exhausted_quota_aborts_before_any_list_request(self):
        with patch.object(watchmode, 'status',
                          return_value={'quota': 2500, 'quotaUsed': 2500}), \
             patch.object(watchmode, 'list_titles') as list_titles:
            with self.assertRaises(CommandError):
                call_command('sync_watchmode', pages=1)
        list_titles.assert_not_called()

    @override_settings(MOVIE_DATA_PROVIDER='watchmode')
    def test_sync_movies_delegates_to_watchmode(self):
        details = {
            'title': 'Tamil Film', 'type': 'movie',
            'original_language': 'ta',
        }
        with patch.object(watchmode, 'status', return_value={'quota': 2500, 'quotaUsed': 0}), \
             patch.object(watchmode, 'genres', return_value=[]), \
             patch.object(watchmode, 'list_titles', return_value={
                 'titles': [{'id': 9, 'tmdb_id': 991, 'title': 'Tamil Film'}],
                 'total_pages': 1,
             }) as list_titles, \
             patch.object(watchmode, 'title_details', return_value=details), \
             patch.object(watchmode, 'title_cast_crew', return_value=[]):
            call_command('sync_movies', pages=1)
        self.assertEqual(list_titles.call_args.kwargs['languages'], 'ta')
        self.assertTrue(Movie.objects.filter(tmdb_id=991).exists())

    def test_item_without_watchmode_id_is_skipped(self):
        with patch.object(watchmode, 'status', return_value={'quota': 2500, 'quotaUsed': 0}), \
             patch.object(watchmode, 'genres', return_value=[]), \
             patch.object(watchmode, 'list_titles', return_value={
                 'titles': [{'tmdb_id': 800, 'title': 'No Id'}],
                 'total_pages': 1,
             }), \
             patch.object(watchmode, 'title_details') as details:
            call_command('sync_watchmode', pages=1, limit=1)
        details.assert_not_called()
        self.assertFalse(Movie.objects.filter(tmdb_id=800).exists())

    def test_tv_details_do_not_clobber_movie(self):
        movie = Movie.objects.create(
            tmdb_id=600, title='My Movie', content_type='movie'
        )
        details = {'title': 'TV Show', 'type': 'tv_series',
                   'original_language': 'ta'}
        with patch.object(watchmode, 'status', return_value={'quota': 2500, 'quotaUsed': 0}), \
             patch.object(watchmode, 'genres', return_value=[]), \
             patch.object(watchmode, 'list_titles', return_value={
                 'titles': [{'id': 3, 'tmdb_id': 600, 'title': 'TV Show',
                             'type': 'tv_series'}],
                 'total_pages': 1,
             }), \
             patch.object(watchmode, 'title_details', return_value=details), \
             patch.object(watchmode, 'title_cast_crew', return_value=[]):
            call_command('sync_watchmode', pages=1, limit=1)
        movie.refresh_from_db()
        self.assertEqual(movie.title, 'My Movie')
        self.assertEqual(movie.content_type, 'movie')

    def test_sparse_details_keep_existing_poster_and_overview(self):
        movie = Movie.objects.create(
            tmdb_id=700, title='Rich',
            poster_path='https://img.example/old.jpg',
            overview='Old overview',
        )
        details = {'title': 'Rich', 'type': 'movie', 'original_language': 'ta'}
        with patch.object(watchmode, 'status', return_value={'quota': 2500, 'quotaUsed': 0}), \
             patch.object(watchmode, 'genres', return_value=[]), \
             patch.object(watchmode, 'list_titles', return_value={
                 'titles': [{'id': 4, 'tmdb_id': 700, 'title': 'Rich'}],
                 'total_pages': 1,
             }), \
             patch.object(watchmode, 'title_details', return_value=details), \
             patch.object(watchmode, 'title_cast_crew', return_value=[]):
            call_command('sync_watchmode', pages=1, limit=1)
        movie.refresh_from_db()
        self.assertEqual(movie.poster_url, 'https://img.example/old.jpg')
        self.assertEqual(movie.overview, 'Old overview')

    def test_language_fallback_when_api_omits_language(self):
        defaults = movie_defaults_from_watchmode(
            {'id': 1, 'tmdb_id': 5, 'type': 'movie'},
            {'title': 'X', 'type': 'movie'},
            fallback_language='ta',
        )
        self.assertEqual(defaults['language'], 'ta')
        # Several languages requested: guessing could mis-file the title.
        defaults = movie_defaults_from_watchmode(
            {'id': 1, 'type': 'movie'}, {'title': 'X', 'type': 'movie'}
        )
        self.assertEqual(defaults['language'], 'other')

    def test_non_iso_language_value_uses_fallback(self):
        # Watchmode sometimes returns names ("Tamil") instead of codes.
        defaults = movie_defaults_from_watchmode(
            {'id': 1, 'type': 'movie'},
            {'title': 'X', 'type': 'movie', 'original_language': 'Tamil'},
            fallback_language='ta',
        )
        self.assertEqual(defaults['language'], 'ta')

    def test_malformed_quota_payload_does_not_crash(self):
        with patch.object(watchmode, 'status', return_value='oops'), \
             patch.object(watchmode, 'genres', return_value=[]), \
             patch.object(watchmode, 'list_titles', return_value={
                 'titles': [], 'total_pages': 1,
             }):
            call_command('sync_watchmode', pages=1)

    def test_unsafe_poster_and_trailer_urls_are_rejected(self):
        defaults = movie_defaults_from_watchmode(
            {'id': 1, 'type': 'movie'},
            {
                'title': 'X', 'type': 'movie',
                'poster': 'javascript:alert(1)',
                'trailer': 'javascript:alert(2)',
                'backdrop': 'data:text/html,x',
            },
        )
        self.assertEqual(defaults['poster_path'], '')
        self.assertEqual(defaults['trailer_url'], '')
        self.assertEqual(defaults['backdrop_path'], '')
